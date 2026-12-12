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
import json
import queue
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import openai_codex
import pytest
from openai_codex import JsonRpcError, TransportClosedError

import rpent.planner.stateless.codex_driver as codex_driver
from rpent.code_policy.toolkit import CodePolicyTools
from rpent.dashboard.events import NullDashboardEventSink, TranscriptEvent
from rpent.planner.codex import PROVIDER_ID, CodexPlanner
from rpent.planner.stateless.codex_driver import (
    CODEX_STATELESS_DISABLED_FEATURES,
    _LockedMcpServer,
    _SubmissionMcpToolkit,
    _TurnSubmissionGate,
    build_stateless_codex_config,
    run_stateless_codex,
)
from rpent.planner.stateless.history import FULL_FEEDBACK_LAYOUT
from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools
from rpent.planner.stateless.retry import RetryBudget
from rpent.planner.utils.http_mcp_server import build_mcp_server
from rpent.prompt.stateless_code import adapt_stateless_system_prompt
from rpent.tools import Toolkit, ToolResult, common
from rpent.tools import tool as declare_tool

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
        move_decl = declare_tool(name="move_arm", readonly=False)(self.move_arm)
        self.add_tool(move_decl.with_handler(self.move_arm))

    def move_arm(self) -> ToolResult:
        return ToolResult(data={"arm": "ready"})

    def finish(self, status: str, summary: str) -> ToolResult:
        return ToolResult(data={"_finish": True, "status": status, "summary": summary})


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
        if "robo.move_arm()" in code:
            self._policy_tools._dispatch("move_arm", {})
            self._state.push_observation({"step": self.cell, "arm": "moved"})
            stdout = f"moved step {self.cell}\n"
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


class _RecordingDashboardSink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def emit(self, event: Any) -> None:
        self.events.append(event)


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
        turn_id: str | None = None,
    ) -> None:
        self._stream_factory = stream_factory
        self._interrupt_error = interrupt_error
        self.interrupt_calls = 0
        self.id = turn_id

    def stream(self) -> AsyncIterator[dict[str, Any]]:
        return self._stream_factory()

    async def interrupt(self) -> None:
        self.interrupt_calls += 1
        if self._interrupt_error is not None:
            raise self._interrupt_error


class _ScriptedThread:
    def __init__(
        self,
        handler: Callable[[list[Any], dict[str, Any]], _ScriptedTurn],
        *,
        thread_id: str | None = None,
    ) -> None:
        self._handler = handler
        self.id = thread_id
        self.turns: list[tuple[list[Any], dict[str, Any], _ScriptedTurn]] = []

    async def turn(self, inputs: list[Any], **options: Any) -> _ScriptedTurn:
        scripted = self._handler(inputs, options)
        self.turns.append((inputs, options, scripted))
        return scripted


class _ScriptedCodex:
    instances: list[_ScriptedCodex] = []
    turn_handler: Callable[[int, list[Any], dict[str, Any]], _ScriptedTurn]
    thread_starts: list[dict[str, Any]] = []
    turn_counter: int = 0

    def __init__(self, config: Any) -> None:
        self.config = config
        self.closed = False
        self.instances.append(self)

    async def thread_start(self, **options: Any) -> _ScriptedThread:
        self.thread_starts.append(options)
        tid = f"thr_{len(self.thread_starts):04d}"

        def _make_turn(inputs: list[Any], turn_opts: dict[str, Any]) -> _ScriptedTurn:
            type(self).turn_counter += 1
            scripted = type(self).turn_handler(
                type(self).turn_counter, inputs, turn_opts
            )
            if scripted.id is None:
                scripted.id = f"trn_{type(self).turn_counter:04d}"
            return scripted

        return _ScriptedThread(_make_turn, thread_id=tid)

    async def close(self) -> None:
        self.closed = True


def _submit_via_mcp(code: str) -> ToolResult:
    """Invoke the active submission MCP toolkit mounted on ``_FakeMcpServer``."""
    return _FakeMcpServer.instances[-1].toolkit.execute_tool("python", {"code": code})


def _fast_retry_budget(
    *,
    max_retries: int = 3,
    max_capacity_retries: int | None = None,
    turn_timeout_s: float | None = 60.0,
    wall_timeout_s: float | None = None,
    backoffs_s: tuple[float, ...] = (0.0, 0.0, 0.0),
    capacity_backoff_s: float = 0.0,
) -> RetryBudget:
    return RetryBudget(
        turn_timeout_s=turn_timeout_s,
        wall_timeout_s=wall_timeout_s,
        max_retries=max_retries,
        max_capacity_retries=max_capacity_retries,
        capacity_backoff_s=capacity_backoff_s,
        backoffs_s=backoffs_s,
        jitter=False,
    )


@pytest.fixture(autouse=True)
def _reset_fakes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _FakeMcpServer.instances.clear()
    _ScriptedCodex.instances.clear()
    _ScriptedCodex.thread_starts.clear()
    _ScriptedCodex.turn_counter = 0
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex_home"))
    monkeypatch.setattr("rpent.tools.toolkit.substitute", lambda value: value)
    monkeypatch.setattr(codex_driver, "HttpMcpServer", _FakeMcpServer)
    monkeypatch.setattr(codex_driver.openai_codex, "AsyncCodex", _ScriptedCodex)
    monkeypatch.setattr(codex_driver, "DEFAULT_RETRY_BACKOFFS_S", (0.0, 0.0, 0.0))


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


def _turn_completed_event(
    status: str = "completed", *, error: dict[str, Any] | None = None
) -> dict[str, Any]:
    turn: dict[str, Any] = {"status": status}
    if error is not None:
        turn["error"] = error
    return {"method": "turn/completed", "payload": {"turn": turn}}


def test_build_stateless_codex_config_overrides(tmp_path: Path) -> None:
    """Verify 20 disabled features, output_token_limit, base_url retries, and catalog pinning."""
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir(parents=True, exist_ok=True)
    (codex_home / "models_cache.json").write_text(
        json.dumps({"models": [{"slug": "gpt-5.4", "display_name": "GPT 5.4"}]}),
        encoding="utf-8",
    )

    cfg_proxy = build_stateless_codex_config(
        mcp_url="http://127.0.0.1:9999/mcp/",
        base_url="https://example.invalid/v1",
        api_key="secret-key",
        cwd=str(tmp_path),
        model="gpt-5.4",
        output_dir=tmp_path / "out_proxy",
    )
    overrides_proxy = set(cfg_proxy.config_overrides)

    # All 20 client-side features disabled.
    assert len(CODEX_STATELESS_DISABLED_FEATURES) == 20
    for feature in CODEX_STATELESS_DISABLED_FEATURES:
        assert f"features.{feature}=false" in overrides_proxy

    # MCP python restriction, output_token_limit=30000, and lightweight submission timeout (30s).
    assert "mcp_servers.rpent.tool_timeout_sec=30" in overrides_proxy
    assert 'mcp_servers.rpent.enabled_tools=["python"]' in overrides_proxy
    assert 'mcp_servers.rpent.default_tools_approval_mode="approve"' in overrides_proxy
    assert 'mcp_servers.rpent.tools.python.approval_mode="approve"' in overrides_proxy
    assert "mcp_servers.rpent.tools.python.output_token_limit=30000" in overrides_proxy
    assert "mcp_servers.rpent.required=true" in overrides_proxy
    assert "features.skip_host_skill_discovery=true" in overrides_proxy
    assert "tools.view_image=false" in overrides_proxy
    assert 'web_search="disabled"' in overrides_proxy
    assert "memories.use_memories=false" in overrides_proxy
    assert "memories.generate_memories=false" in overrides_proxy

    # Custom base_url disables SDK retries and skips model_catalog_json pinning.
    assert f"model_providers.{PROVIDER_ID}.stream_max_retries=0" in overrides_proxy
    assert f"model_providers.{PROVIDER_ID}.request_max_retries=0" in overrides_proxy
    assert not any("model_catalog_json=" in item for item in overrides_proxy)

    # When base_url=None and model is in models_cache.json, pin model_catalog_json.
    out_direct = tmp_path / "out_direct"
    cfg_direct = build_stateless_codex_config(
        mcp_url="http://127.0.0.1:9999/mcp/",
        base_url=None,
        api_key=None,
        cwd=str(tmp_path),
        model="gpt-5.4",
        output_dir=out_direct,
    )
    overrides_direct = set(cfg_direct.config_overrides)
    # Submission MCP stays at 30s default.
    assert "mcp_servers.rpent.tool_timeout_sec=30" in overrides_direct
    assert f"model_providers.{PROVIDER_ID}.stream_max_retries=0" not in overrides_direct
    assert (
        f"model_providers.{PROVIDER_ID}.request_max_retries=0" not in overrides_direct
    )
    pinned_path = out_direct / "model-catalog.json"
    assert pinned_path.is_file()
    assert f"model_catalog_json={json.dumps(str(pinned_path))}" in overrides_direct
    assert json.loads(pinned_path.read_text(encoding="utf-8")) == {
        "models": [{"slug": "gpt-5.4", "display_name": "GPT 5.4"}]
    }


def test_build_stateless_codex_config_rejects_host_mcp_servers(tmp_path: Path) -> None:
    """_reject_host_mcp_servers blocks active host mcp_servers and any rpent override."""
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir(parents=True, exist_ok=True)
    cfg_file = codex_home / "config.toml"

    # Active extra MCP server in CODEX_HOME/config.toml is rejected.
    cfg_file.write_text(
        '[mcp_servers.external]\ncommand = "echo"\n',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="configures extra mcp_servers"):
        build_stateless_codex_config(
            mcp_url="http://127.0.0.1:9999/mcp/",
            base_url=None,
            api_key=None,
            cwd=str(tmp_path),
        )

    # [mcp_servers.rpent] is rejected even when disabled.
    cfg_file.write_text(
        "[mcp_servers.rpent]\nenabled = false\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match=r"\[mcp_servers\.rpent\]"):
        build_stateless_codex_config(
            mcp_url="http://127.0.0.1:9999/mcp/",
            base_url=None,
            api_key=None,
            cwd=str(tmp_path),
        )

    # Disabled non-rpent MCP server is permitted.
    cfg_file.write_text(
        "[mcp_servers.other]\nenabled = false\n",
        encoding="utf-8",
    )
    cfg = build_stateless_codex_config(
        mcp_url="http://127.0.0.1:9999/mcp/",
        base_url=None,
        api_key=None,
        cwd=str(tmp_path),
    )
    assert 'mcp_servers.rpent.enabled_tools=["python"]' in cfg.config_overrides


def test_codex_stateless_ephemeral_threads_images_interrupt_and_usage(
    tmp_path: Path,
) -> None:
    """Verify FULL_FEEDBACK format, labeled ImageInput + disk persistence, interrupt & usage."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=True)
    recorded_inputs: list[list[Any]] = []
    recorded_turns: list[_ScriptedTurn] = []

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_opts
        recorded_inputs.append(list(inputs))
        if turn_num == 1:
            code = "robo.move_arm()"

            async def stream_turn_1() -> AsyncIterator[dict[str, Any]]:
                receipt = _submit_via_mcp(code)
                assert receipt.data["accepted"] is True
                assert receipt.data["motion_attempted"] is False
                yield _token_usage_event(inp=100, cached=20, out=15, reasoning=5)
                yield _mcp_python_completed_event(code)
                yield _turn_completed_event("interrupted")

            turn = _ScriptedTurn(stream_turn_1)
        else:
            code = "robo.finish(status='success', summary='done')"

            async def stream_turn_2() -> AsyncIterator[dict[str, Any]]:
                receipt = _submit_via_mcp(code)
                assert receipt.data["accepted"] is True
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

    assert result.stop_reason == "finish"
    assert result.error is None
    assert result.stop_info is not None
    assert result.stop_info["cleanup_complete"] is True
    assert result.finish_result == {
        "_finish": True,
        "status": "success",
        "summary": "block stacked",
    }

    # Every turn opens an ephemeral thread with separated base_instructions.
    assert len(_ScriptedCodex.thread_starts) == 2
    expected_system_prompt = adapt_stateless_system_prompt(
        SYSTEM_PROMPT, transport="codex"
    )
    for opts in _ScriptedCodex.thread_starts:
        assert opts["ephemeral"] is True
        assert opts["base_instructions"] == expected_system_prompt
        assert opts["developer_instructions"] == ""

    # Each turn receives [TextInput(prompt), TextInput(img.label), ImageInput(data-url)].
    expected_url = (
        f"data:image/png;base64,{base64.b64encode(PNG_BYTES).decode('ascii')}"
    )
    for turn_inputs in recorded_inputs:
        assert len(turn_inputs) == 3
        assert isinstance(turn_inputs[0], openai_codex.TextInput)
        assert turn_inputs[0].text.startswith(f"FULL_FEEDBACK {FULL_FEEDBACK_LAYOUT}\n")
        assert isinstance(turn_inputs[1], openai_codex.TextInput)
        assert (
            turn_inputs[1].text == "Current camera: cam_wrist (pixel_xy=[column,row])"
        )
        assert isinstance(turn_inputs[2], openai_codex.ImageInput)
        assert turn_inputs[2].url == expected_url

    # Turn images persisted under output_dir/stateless/input-images/.
    saved_images = sorted((tmp_path / "stateless" / "input-images").glob("*.png"))
    assert len(saved_images) == 2
    assert saved_images[0].name.startswith("turn_0001_00_")
    assert saved_images[1].name.startswith("turn_0002_00_")
    assert all(path.read_bytes() == PNG_BYTES for path in saved_images)

    # Turn 2 prompt includes Turn 1's CellRecord + ACT receipt in JSONL history.
    assert "cell_000001" in recorded_inputs[1][0].text
    assert "robo.move_arm()" in recorded_inputs[1][0].text
    assert '"primitive": "move_arm"' in recorded_inputs[1][0].text
    assert '"arm": "ready"' in recorded_inputs[1][0].text

    # interrupt() called once per python mcpToolCall completion.
    assert [t.interrupt_calls for t in recorded_turns] == [1, 1]

    # Cumulative token usage summed across ephemeral threads.
    assert result.stats["usage_observed"] is True
    assert result.stats["total_input_tokens"] == 240
    assert result.stats["total_cached_input_tokens"] == 50
    assert result.stats["total_output_tokens"] == 40
    assert result.stats["total_reasoning_output_tokens"] == 12
    assert result.stats["reasoning_output_tokens"] == 12
    assert result.stats["turns_used"] == 2
    assert result.stats["cells_executed"] == 2
    assert result.stats["tool_calls"] == 2
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "finish"
    assert result.stop_info["category"] == "finish"


def test_codex_stateless_no_images_omits_image_inputs(tmp_path: Path) -> None:
    """When no_images=True, turn_inputs contains only TextInput and no input-images/."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=True)
    recorded_inputs: list[list[Any]] = []

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, turn_opts
        recorded_inputs.append(list(inputs))
        code = "robo.finish(status='success', summary='done')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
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

    assert result.stop_reason == "finish"
    assert len(recorded_inputs) == 1
    assert len(recorded_inputs[0]) == 1
    assert isinstance(recorded_inputs[0][0], openai_codex.TextInput)
    assert not (tmp_path / "stateless" / "input-images").exists()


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
            _submit_via_mcp(code)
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

    assert result.stop_reason == "finish"
    assert result.error is None
    assert result.finish_result is not None
    assert len(_ScriptedCodex.instances) == 3
    assert all(inst.closed for inst in _ScriptedCodex.instances)
    assert result.stats["turns_used"] == 1


@pytest.mark.asyncio
async def test_codex_stateless_turn_failed_transient_retries_and_non_retryable_stops(
    tmp_path: Path,
) -> None:
    """turn/completed failed retries on transient code/503, fails fast on 401/400."""
    # 1. Transient failures (ratelimitexceeded then HTTP 503) retry and succeed.
    policy_tools_ok, _ = _make_stateless_toolkit(tmp_path / "ok", include_image=False)

    def handle_transient(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        if turn_num == 1:

            async def rate_limited() -> AsyncIterator[dict[str, Any]]:
                yield _turn_completed_event(
                    "failed",
                    error={
                        "message": "rate limit hit",
                        "codex_error_info": "ratelimitexceeded",
                    },
                )

            return _ScriptedTurn(rate_limited)
        if turn_num == 2:

            async def http_503() -> AsyncIterator[dict[str, Any]]:
                yield _turn_completed_event(
                    "failed",
                    error={
                        "message": "service unavailable",
                        "codexErrorInfo": {"httpStatusCode": 503},
                    },
                )

            return _ScriptedTurn(http_503)

        code = "robo.finish(status='success', summary='retried ok')"

        async def ok_stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(ok_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_transient)
    result_ok = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools_ok,
        max_turns=3,
        output_dir=tmp_path / "ok",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )
    assert result_ok.stop_reason == "finish"
    assert result_ok.finish_result is not None
    assert len(_ScriptedCodex.instances) == 3
    assert result_ok.stats["transient_retries"] == 2
    assert result_ok.stats["retries_used"] == 2

    # 2. Non-retryable 401 failure stops immediately without retrying.
    _ScriptedCodex.instances.clear()
    _ScriptedCodex.turn_counter = 0
    policy_tools_err, _ = _make_stateless_toolkit(tmp_path / "err", include_image=False)

    def handle_non_retryable(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def unauthorized() -> AsyncIterator[dict[str, Any]]:
            yield _turn_completed_event(
                "failed",
                error={
                    "message": "unauthorized request",
                    "codex_error_info": {"http_status_code": 401},
                },
            )

        return _ScriptedTurn(unauthorized)

    _ScriptedCodex.turn_handler = staticmethod(handle_non_retryable)
    result_err = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools_err,
        max_turns=3,
        output_dir=tmp_path / "err",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
    )
    assert result_err.stop_reason == "planner_error"
    assert result_err.error is not None
    assert "unauthorized" in result_err.error.lower()
    assert len(_ScriptedCodex.instances) == 1


@pytest.mark.asyncio
async def test_codex_stateless_capacity_will_retry_fast_aborts_and_retries(
    tmp_path: Path,
) -> None:
    """will_retry=true + 'at capacity' immediately interrupts, resets, and retries."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    turns_created: list[_ScriptedTurn] = []

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        if turn_num == 1:

            async def capacity_stream() -> AsyncIterator[dict[str, Any]]:
                yield {
                    "method": "error",
                    "payload": {
                        "will_retry": True,
                        "message": "Upstream pool is currently at capacity",
                    },
                }
                # Should be fast-aborted before reaching turn/completed.
                yield _turn_completed_event("completed")

            turn = _ScriptedTurn(capacity_stream)
        else:
            code = "robo.finish(status='success', summary='after capacity retry')"

            async def ok_stream() -> AsyncIterator[dict[str, Any]]:
                _submit_via_mcp(code)
                yield _mcp_python_completed_event(code)
                yield _turn_completed_event("interrupted")

            turn = _ScriptedTurn(ok_stream)
        turns_created.append(turn)
        return turn

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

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
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "finish"
    assert result.finish_result is not None
    assert len(turns_created) == 2
    # Turn 1 was interrupted immediately on the capacity error event.
    assert turns_created[0].interrupt_calls == 1
    assert len(_ScriptedCodex.instances) == 2
    assert _ScriptedCodex.instances[0].closed is True
    assert result.stats["capacity_fast_retries"] == 1
    assert result.stats["transient_retries"] == 0
    assert result.stats["retries_used"] == 1


@pytest.mark.asyncio
async def test_codex_stateless_reasoning_deltas_and_summary_dict_list(
    tmp_path: Path,
) -> None:
    """Extract both item/reasoning/summaryTextDelta and dict-list reasoning summaries."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    sink = _RecordingDashboardSink()

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='reasoned')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            # 1. Completed reasoning item with dict-list summary.
            yield {
                "method": "item/completed",
                "payload": {
                    "item": {
                        "type": "reasoning",
                        "id": "rs_1",
                        "summary": [
                            {"type": "summary_text", "text": "Inspect gripper pose."},
                            {"type": "summary_text", "text": "Plan lift."},
                        ],
                    }
                },
            }
            # 2. Partial reasoning deltas flushed on post-accept interrupt.
            yield {
                "method": "item/reasoning/summaryTextDelta",
                "payload": {"item_id": "rs_2", "delta": "Delta part 1 "},
            }
            yield {
                "method": "item/reasoning/summaryTextDelta",
                "payload": {"item_id": "rs_2", "delta": "and part 2."},
            }
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    output_path = tmp_path / "codex_reasoning.log"
    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
        output_dir=tmp_path,
        output_path=output_path,
        dashboard_events=sink,
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
    )

    assert result.stop_reason == "finish"
    thinking_texts = [
        ev.payload["text"]
        for ev in sink.events
        if isinstance(ev, TranscriptEvent) and ev.payload.get("type") == "thinking"
    ]
    assert "Inspect gripper pose.\nPlan lift." in thinking_texts
    assert "Delta part 1 and part 2." in thinking_texts

    output_text = output_path.read_text(encoding="utf-8")
    assert "[codex-reasoning] Inspect gripper pose.\nPlan lift." in output_text
    assert "[codex-reasoning] Delta part 1 and part 2." in output_text


@pytest.mark.asyncio
async def test_codex_stateless_default_sandbox_and_ephemeral_cwd_cleanup(
    tmp_path: Path,
) -> None:
    """Stateless Codex defaults sandbox to 'read-only' and cleans up cwd=None temp dir."""
    planner = CodexPlanner(
        output_dir=str(tmp_path),
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
    )
    assert planner._sandbox == "read-only"
    assert planner._explicit_repo_root is None

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    observed_cwds: list[Path] = []
    existed_during_turn: list[bool] = []

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs
        cwd_path = Path(turn_opts["cwd"])
        observed_cwds.append(cwd_path)
        existed_during_turn.append(cwd_path.is_dir())
        code = "robo.finish(status='success', summary='cwd isolated')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        cwd=None,
        no_images=True,
    )

    assert result.stop_reason == "finish"
    assert len(observed_cwds) == 1
    temp_cwd = observed_cwds[0]
    assert temp_cwd.name.startswith("rpent_stateless_codex_")
    assert existed_during_turn == [True]
    assert _ScriptedCodex.thread_starts[0]["cwd"] == str(temp_cwd)
    assert _ScriptedCodex.instances[0].config.cwd == str(temp_cwd)
    # Isolated temporary directory is removed after run_stateless_codex exits.
    assert not temp_cwd.exists()


@pytest.mark.asyncio
async def test_codex_stateless_no_code_notes_and_retry_limit(
    tmp_path: Path,
) -> None:
    """No-code assistant text is recorded in JSONL history and stops with stop_reason='model_output'."""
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

    # max_no_code_retries=2 -> stops on the 3rd consecutive no-code turn with stop_reason="model_output".
    assert result.stop_reason == "model_output"
    assert result.finish_result is None
    assert result.error is None
    assert result.stats["turns_used"] == 3
    assert result.stats["cells_executed"] == 0
    assert len(seen_prompts) == 3
    assert seen_prompts[0].startswith(f"FULL_FEEDBACK {FULL_FEEDBACK_LAYOUT}\n")
    assert (
        '"assistant_note": {"text": "planning step 1 without python", "turn": 1}'
        in (seen_prompts[1])
    )
    assert (
        '"assistant_note": {"text": "planning step 2 without python", "turn": 2}'
        in (seen_prompts[2])
    )


def test_disabled_host_skills_override_handles_symlink_cycles(tmp_path: Path) -> None:
    """Symlink cycles in host skill roots must not infinite-loop and still disable SKILL.md."""
    skills_root = tmp_path / "codex_home" / "skills"
    skill_dir = skills_root / "real_skill"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("---\nname: real\n---\n", encoding="utf-8")

    # Create a direct self-loop, a parent loop, and a broken symlink.
    (skill_dir / "self_loop").symlink_to(skill_dir, target_is_directory=True)
    (skill_dir / "parent_loop").symlink_to(skills_root, target_is_directory=True)
    (skills_root / "broken_link").symlink_to(tmp_path / "does_not_exist")

    override = codex_driver._disabled_host_skills_override(str(tmp_path))
    assert override is not None
    assert str(skill_md.resolve()) in override


@pytest.mark.asyncio
async def test_codex_stateless_rejects_plain_code_policy_tools(tmp_path: Path) -> None:
    """Passing plain CodePolicyTools (not StatelessCodePolicyTools) raises TypeError."""
    state = _FakeEnvState(include_image=False)
    robot = _FakeRobotToolkit(state=state)
    plain_policy = CodePolicyTools(robot, output_dir=tmp_path, include_images=False)
    try:
        with pytest.raises(
            TypeError,
            match="Stateless Codex planner requires StatelessCodePolicyTools",
        ):
            await run_stateless_codex(
                system_prompt=SYSTEM_PROMPT,
                user_message=TASK_PROMPT,
                toolkit=plain_policy,
                max_turns=2,
                output_dir=tmp_path,
                dashboard_events=NullDashboardEventSink(),
                thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
                turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
                no_images=True,
            )
    finally:
        plain_policy.close()


@pytest.mark.asyncio
async def test_codex_stateless_no_code_retries_do_not_consume_max_turns(
    tmp_path: Path,
) -> None:
    """No-code retries do not deduct from max_turns; exhausting executed cells yields 'tool_limit'."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    turn_calls: list[int] = []

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        turn_calls.append(turn_num)
        # Turns 1 and 3 produce plain text (no python cell); turns 2 and 4 run python cells.
        if turn_num in {1, 3}:

            async def plain_stream() -> AsyncIterator[dict[str, Any]]:
                yield {
                    "method": "item/completed",
                    "payload": {
                        "item": {
                            "type": "agentMessage",
                            "text": f"thinking without code #{turn_num}",
                        }
                    },
                }
                yield _turn_completed_event("completed")

            return _ScriptedTurn(plain_stream)

        code = "robo.move_arm()"

        async def cell_stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _token_usage_event(inp=50 * turn_num, out=10)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(cell_stream)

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
        max_no_code_retries=2,
    )

    assert result.stop_reason == "tool_limit"
    assert result.error is None
    assert result.stats["turns_used"] == 4
    assert result.stats["cells_executed"] == 2
    assert result.stats["tool_calls"] == 2
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "tool_limit"
    assert result.stop_info["category"] == "budget"
    assert turn_calls == [1, 2, 3, 4]


@pytest.mark.parametrize(
    "interactive_kwargs",
    [
        {"input_queue": queue.Queue()},
        {"dashboard_interaction": Mock()},
    ],
    ids=["input_queue", "dashboard_interaction"],
)
def test_codex_stateless_accepts_interactive_inputs_and_rejects_both(
    tmp_path: Path, interactive_kwargs: dict[str, Any]
) -> None:
    """CodexPlanner(stateless=True).solve() accepts dashboard_interaction/input_queue separately."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='ok')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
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
        max_turns=2,
        **interactive_kwargs,
    )
    assert result.stop_reason == "finish"

    with pytest.raises(
        ValueError,
        match="input_queue and dashboard_interaction cannot be used together",
    ):
        planner.solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            input_queue=queue.Queue(),
            dashboard_interaction=Mock(),
        )


@pytest.mark.asyncio
async def test_codex_stateless_timeout_and_cancellation_call_cancel_active_and_wait(
    tmp_path: Path,
) -> None:
    """Timeout and cancellation both drain active cells via cancel_active_and_wait()."""
    # 1. Timeout path.
    policy_tools_timeout, _ = _make_stateless_toolkit(
        tmp_path / "timeout", include_image=False
    )
    cancel_calls_timeout = 0

    def _record_cancel_timeout() -> None:
        nonlocal cancel_calls_timeout
        cancel_calls_timeout += 1

    policy_tools_timeout.cancel_active_and_wait = _record_cancel_timeout  # type: ignore[method-assign]

    def handle_hang(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def hang_stream() -> AsyncIterator[dict[str, Any]]:
            await asyncio.sleep(10.0)
            yield _turn_completed_event("completed")  # pragma: no cover

        return _ScriptedTurn(hang_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_hang)
    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools_timeout,
        max_turns=2,
        output_dir=tmp_path / "timeout",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        timeout_s=0.05,
        no_images=True,
    )
    assert result.stop_reason in {
        "wall_budget_exhausted",
        "retry_wall_budget_exhausted",
    }
    assert result.stop_info is not None
    expected_cat = (
        "error" if result.stop_reason == "retry_wall_budget_exhausted" else "timeout"
    )
    assert result.stop_info["category"] == expected_cat
    assert cancel_calls_timeout == 1

    # 2. Cancellation path.
    policy_tools_cancel, _ = _make_stateless_toolkit(
        tmp_path / "cancel", include_image=False
    )
    cancel_calls_cancel = 0

    def _record_cancel_cancelled() -> None:
        nonlocal cancel_calls_cancel
        cancel_calls_cancel += 1

    policy_tools_cancel.cancel_active_and_wait = _record_cancel_cancelled  # type: ignore[method-assign]
    stream_started = asyncio.Event()

    def handle_cancel(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def wait_stream() -> AsyncIterator[dict[str, Any]]:
            stream_started.set()
            await asyncio.sleep(10.0)
            yield _turn_completed_event("completed")  # pragma: no cover

        return _ScriptedTurn(wait_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_cancel)
    task = asyncio.create_task(
        run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools_cancel,
            max_turns=2,
            output_dir=tmp_path / "cancel",
            dashboard_events=NullDashboardEventSink(),
            thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
            turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
            timeout_s=10.0,
            no_images=True,
        )
    )
    await asyncio.wait_for(stream_started.wait(), timeout=2.0)
    task.cancel()
    cancel_result = await task
    assert cancel_result.stop_reason == "cancelled"
    assert cancel_result.error is None
    assert cancel_result.stop_info is not None
    assert cancel_result.stop_info["category"] == "cancelled"
    assert cancel_calls_cancel == 1
    assert (tmp_path / "cancel" / "stateless" / "report.json").is_file()


@pytest.mark.asyncio
async def test_codex_stateless_same_turn_syntax_error_keeps_gate_open_and_accepts_retry(
    tmp_path: Path,
) -> None:
    """Invalid syntax returns accepted=False without closing gate; valid retry in same turn succeeds."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    receipts: list[dict[str, Any]] = []

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def stream() -> AsyncIterator[dict[str, Any]]:
            # 1. Invalid syntax submission: rejected, gate remains open.
            bad = _submit_via_mcp("def broken(:")
            receipts.append(bad.to_dict())
            assert bad.is_error is True
            yield _mcp_python_completed_event("def broken(:")

            # 2. Fixed valid submission in the SAME turn: accepted.
            good_code = "robo.finish(status='success', summary='fixed syntax')"
            good = _submit_via_mcp(good_code)
            receipts.append(good.to_dict())
            assert good.is_error is False
            yield _token_usage_event(inp=80, out=20)
            yield _mcp_python_completed_event(good_code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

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
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "finish"
    assert result.finish_result == {
        "_finish": True,
        "status": "success",
        "summary": "block stacked",
    }
    assert len(receipts) == 2
    assert receipts[0]["accepted"] is False
    assert receipts[0]["code"] == "invalid_submission"
    assert "SyntaxError" in receipts[0]["error"]
    assert receipts[1] == {
        "accepted": True,
        "cell_id": "cell_000001",
        "planner_turn": 1,
        "motion_attempted": False,
    }
    assert result.stats["turns_used"] == 1
    assert result.stats["cells_executed"] == 1

    turn_meta = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert len(turn_meta["submission_attempts"]) == 2
    assert turn_meta["submission_attempts"][0]["code"] == "invalid_submission"
    assert turn_meta["submission_attempts"][1]["accepted"] is True


@pytest.mark.asyncio
async def test_codex_stateless_second_submission_in_same_turn_returns_cell_limit(
    tmp_path: Path,
) -> None:
    """After one valid submission is accepted, a second submission in the same turn gets cell_limit."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    second_receipt: dict[str, Any] = {}

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def stream() -> AsyncIterator[dict[str, Any]]:
            first = _submit_via_mcp("robo.finish(status='success', summary='first')")
            assert first.data["accepted"] is True
            second = _submit_via_mcp("robo.move_arm()")
            second_receipt.update(second.to_dict())
            assert second.is_error is True
            yield _token_usage_event(inp=60, out=10)
            yield _mcp_python_completed_event(
                "robo.finish(status='success', summary='first')"
            )
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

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
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "finish"
    assert second_receipt["accepted"] is False
    assert second_receipt["code"] == "cell_limit"
    assert result.stats["cells_executed"] == 1
    assert result.stats["tool_calls"] == 1


@pytest.mark.asyncio
async def test_codex_stateless_capacity_fast_abort_closes_gate_preventing_double_execution(
    tmp_path: Path,
) -> None:
    """Capacity fast-abort atomically closes the gate before interrupting, rejecting late in-flight MCP calls."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    late_receipts: list[dict[str, Any]] = []
    executed_codes: list[str] = []
    orig_execute = policy_tools.execute_tool

    def _spy_execute(name: str, input_dict: dict[str, Any]) -> ToolResult:
        executed_codes.append(str(input_dict.get("code", "")))
        return orig_execute(name, input_dict)

    policy_tools.execute_tool = _spy_execute  # type: ignore[method-assign]

    class _InterruptSpyTurn(_ScriptedTurn):
        async def interrupt(self) -> None:
            # Simulate an in-flight MCP request arriving right as capacity fast-abort interrupts.
            late = _submit_via_mcp("robo.move_arm()")
            late_receipts.append(late.to_dict())
            await super().interrupt()

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        if turn_num == 1:

            async def cap_stream() -> AsyncIterator[dict[str, Any]]:
                yield {
                    "method": "error",
                    "payload": {
                        "will_retry": True,
                        "message": "Upstream pool is currently at capacity",
                    },
                }
                yield _turn_completed_event("completed")

            return _InterruptSpyTurn(cap_stream)

        code = "robo.finish(status='success', summary='clean single exec')"

        async def ok_stream() -> AsyncIterator[dict[str, Any]]:
            rec = _submit_via_mcp(code)
            assert rec.data["accepted"] is True
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(ok_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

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
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "finish"
    assert len(late_receipts) == 1
    assert late_receipts[0]["accepted"] is False
    assert late_receipts[0]["code"] == "cell_limit"
    # Robot only executed the accepted code from retry attempt 2, never the blocked late call.
    assert executed_codes == [
        "robo.finish(status='success', summary='clean single exec')"
    ]
    assert result.stats["cells_executed"] == 1
    assert result.stats["capacity_fast_retries"] == 1


@pytest.mark.asyncio
async def test_codex_stateless_executes_robot_only_after_turn_converges(
    tmp_path: Path,
) -> None:
    """Host executes policy_tools.execute_tool strictly after the Codex turn stream completes."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    timeline: list[str] = []
    orig_execute = policy_tools.execute_tool

    def _recording_execute(name: str, input_dict: dict[str, Any]) -> ToolResult:
        timeline.append("robot_executed")
        return orig_execute(name, input_dict)

    policy_tools.execute_tool = _recording_execute  # type: ignore[method-assign]

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='ordered')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            rec = _submit_via_mcp(code)
            assert rec.data["accepted"] is True
            assert rec.data["motion_attempted"] is False
            timeline.append("mcp_submitted")
            yield _token_usage_event(inp=40, out=10)
            yield _mcp_python_completed_event(code)
            timeline.append("turn_completed_yielded")
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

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
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "finish"
    assert timeline == ["mcp_submitted", "turn_completed_yielded", "robot_executed"]


@pytest.mark.asyncio
async def test_codex_stateless_retry_budget_capacity_unlimited_and_wall_budget_exhausted(
    tmp_path: Path,
) -> None:
    """Verify independent unlimited capacity retries, pre-turn wall_budget_exhausted, and retry_wall_budget_exhausted."""
    import time as _time

    # 1. Capacity errors retry independently of max_retries=1 (5 capacity failures then succeed).
    policy_cap, _ = _make_stateless_toolkit(tmp_path / "cap", include_image=False)

    def handle_many_capacity(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        if turn_num <= 5:

            async def cap_stream() -> AsyncIterator[dict[str, Any]]:
                yield {
                    "method": "error",
                    "payload": {
                        "will_retry": True,
                        "message": f"Backend at capacity #{turn_num}",
                    },
                }

            return _ScriptedTurn(cap_stream)

        code = "robo.finish(status='success', summary='survived 5 capacity errors')"

        async def ok_stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(ok_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_many_capacity)
    res_cap = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_cap,
        max_turns=3,
        output_dir=tmp_path / "cap",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(max_retries=1, max_capacity_retries=None),
    )
    assert res_cap.stop_reason == "finish"
    assert res_cap.stats["capacity_fast_retries"] == 5
    assert res_cap.stats["transient_retries"] == 0
    assert res_cap.stats["retries_used"] == 5

    # 2. Pre-turn wall budget already exhausted -> wall_budget_exhausted.
    _ScriptedCodex.instances.clear()
    _ScriptedCodex.turn_counter = 0
    policy_wall, _ = _make_stateless_toolkit(tmp_path / "wall", include_image=False)
    expired_budget = RetryBudget(
        turn_timeout_s=10.0,
        wall_timeout_s=1.0,
        started=_time.monotonic() - 10.0,
        jitter=False,
    )
    res_wall = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_wall,
        max_turns=3,
        output_dir=tmp_path / "wall",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
        retry_budget=expired_budget,
    )
    assert res_wall.stop_reason == "wall_budget_exhausted"
    assert res_wall.stop_info is not None
    assert res_wall.stop_info["reason"] == "wall_budget_exhausted"
    assert res_wall.stop_info["category"] == "timeout"
    assert res_wall.stats["turns_used"] == 0

    # 3. Retry backoff exceeds remaining wall budget -> retry_wall_budget_exhausted.
    _ScriptedCodex.instances.clear()
    _ScriptedCodex.turn_counter = 0
    policy_rwall, _ = _make_stateless_toolkit(tmp_path / "rwall", include_image=False)

    def handle_transient_fail(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def fail_stream() -> AsyncIterator[dict[str, Any]]:
            raise TransportClosedError("transient disconnect")
            yield {}  # pragma: no cover

        return _ScriptedTurn(fail_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_transient_fail)
    tight_budget = RetryBudget(
        turn_timeout_s=10.0,
        wall_timeout_s=10.0,
        max_retries=3,
        backoffs_s=(30.0,),
        jitter=False,
    )
    res_rwall = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_rwall,
        max_turns=3,
        output_dir=tmp_path / "rwall",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
        retry_budget=tight_budget,
    )
    assert res_rwall.stop_reason == "retry_wall_budget_exhausted"
    assert res_rwall.error is not None
    assert "transient disconnect" in res_rwall.error
    assert res_rwall.stop_info is not None
    assert res_rwall.stop_info["reason"] == "retry_wall_budget_exhausted"
    assert res_rwall.stop_info["category"] == "error"
    assert res_rwall.stop_info["allow_new_session"] is False
    assert res_rwall.stop_info["result_delivery_complete"] is False
    assert res_rwall.stop_info["error_preceded_cancel"] is True
    assert res_rwall.stats["retries_used"] == 0


@pytest.mark.asyncio
async def test_codex_stateless_token_window_exceeded_stop_info(tmp_path: Path) -> None:
    """ContextBudgetExceededError stops with token_window_exceeded and category='budget'."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        context_window=10,
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "token_window_exceeded"
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "token_window_exceeded"
    assert result.stop_info["category"] == "budget"
    assert (tmp_path / "stateless" / "turn_0001.json").is_file()
    assert (tmp_path / "stateless" / "report.json").is_file()


@pytest.mark.asyncio
async def test_codex_stateless_persists_full_stateless_artifacts_and_mcp_server_compat(
    tmp_path: Path,
) -> None:
    """Verify stateless/{system_prompt.txt,input-images/,submissions/,turn_XXXX.json,report.json} & HttpMcpServer compat."""
    # Verify _SubmissionMcpToolkit builds cleanly with real HttpMcpServer's build_mcp_server.
    gate = _TurnSubmissionGate()
    sub_toolkit = _SubmissionMcpToolkit(gate)
    mcp_srv = build_mcp_server(sub_toolkit)  # type: ignore[arg-type]
    assert mcp_srv is not None
    assert [d.name for d in sub_toolkit.list_tools()] == ["python"]
    assert [d.name for d in sub_toolkit.get_tool_definitions()] == ["python"]
    assert "python" in sub_toolkit.tools

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=True)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='all artifacts')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _token_usage_event(inp=111, cached=22, out=33, reasoning=4)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=False,
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "finish"
    stateless_dir = tmp_path / "stateless"
    assert (stateless_dir / "system_prompt.txt").read_text(
        encoding="utf-8"
    ) == adapt_stateless_system_prompt(SYSTEM_PROMPT, transport="codex")

    images = list((stateless_dir / "input-images").glob("turn_0001_00_*.png"))
    assert len(images) == 1
    assert images[0].read_bytes() == PNG_BYTES

    sub_py = stateless_dir / "submissions" / "turn_0001.py"
    sub_json = stateless_dir / "submissions" / "turn_0001.json"
    assert sub_py.read_text(encoding="utf-8") == (
        "robo.finish(status='success', summary='all artifacts')"
    )
    sub_meta = json.loads(sub_json.read_text(encoding="utf-8"))
    assert sub_meta["receipt"]["accepted"] is True
    assert sub_meta["receipt"]["cell_id"] == "cell_000001"
    assert sub_meta["receipt"]["motion_attempted"] is False

    turn_data = json.loads(
        (stateless_dir / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn_data["turn"] == 1
    assert turn_data["request_text"].startswith(
        f"FULL_FEEDBACK {FULL_FEEDBACK_LAYOUT}\n"
    )
    assert turn_data["thread_id"] == "thr_0001"
    assert turn_data["turn_id"] == "trn_0001"
    assert len(turn_data["submission_attempts"]) == 1
    assert turn_data["usage"] == {
        "input_tokens": 111,
        "cached_input_tokens": 22,
        "output_tokens": 33,
        "reasoning_output_tokens": 4,
    }
    assert isinstance(turn_data["elapsed_s"], float)
    assert turn_data["stop_reason"] == "finish"

    report_data = json.loads(
        (stateless_dir / "report.json").read_text(encoding="utf-8")
    )
    assert report_data["stop_reason"] == "finish"
    assert report_data["stop_info"]["category"] == "finish"
    assert report_data["stats"]["turns_used"] == 1
    assert report_data["stats"]["cells_executed"] == 1
    assert report_data["stats"]["tool_calls"] == 1
    assert len(report_data["retry_attempts"]) == 1


@pytest.mark.asyncio
async def test_codex_stateless_reset_runtime_fail_closed_on_mcp_stop_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When HttpMcpServer.stop() returns False during retry reset, fail closed without starting a second server."""

    class _StickyMcpServer(_FakeMcpServer):
        def stop(self) -> bool:
            self.stopped = True
            return False

    monkeypatch.setattr(codex_driver, "HttpMcpServer", _StickyMcpServer)
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def fail_stream() -> AsyncIterator[dict[str, Any]]:
            raise TransportClosedError("transient disconnect")
            yield {}  # pragma: no cover

        return _ScriptedTurn(fail_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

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
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "planner_error"
    assert result.error is not None
    assert "failed to stop cleanly" in result.error.lower()
    assert result.stop_info is not None
    assert result.stop_info["cleanup_complete"] is False
    # Handle retained: never spun up a second MCP server.
    assert len(_FakeMcpServer.instances) == 1
    assert _FakeMcpServer.instances[0].stopped is True


@pytest.mark.asyncio
async def test_codex_stateless_mcp_start_cancel_stops_server_and_returns_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling while HttpMcpServer.start() is running stops the server and returns cancelled."""
    import threading

    start_entered = threading.Event()
    release_start = threading.Event()

    class _BlockingStartMcpServer(_FakeMcpServer):
        def start(self) -> str:
            self.started = True
            start_entered.set()
            release_start.wait(timeout=2.0)
            return "http://127.0.0.1:0/mcp/"

        def stop(self) -> bool:
            self.stopped = True
            release_start.set()
            return True

    monkeypatch.setattr(codex_driver, "HttpMcpServer", _BlockingStartMcpServer)
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    task = asyncio.create_task(
        run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
            turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
            no_images=True,
        )
    )
    await asyncio.to_thread(start_entered.wait, 2.0)
    task.cancel()
    release_start.set()
    result = await task

    assert result.stop_reason == "cancelled"
    assert result.error is None
    assert len(_FakeMcpServer.instances) == 1
    assert _FakeMcpServer.instances[0].stopped is True
    assert (tmp_path / "stateless" / "report.json").is_file()


@pytest.mark.asyncio
async def test_codex_stateless_observation_native_finish_short_circuits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ObservationSnapshot.native_finish short-circuits with stop_reason='native_task_success'."""
    from rpent.planner.stateless.observation import ObservationSnapshot

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    native_payload = {"_finish": True, "status": "success", "summary": "env done"}

    monkeypatch.setattr(
        codex_driver.ObservationCollector,
        "collect",
        lambda self: ObservationSnapshot(
            state={"step": 0},
            text='{"step": 0}',
            native_finish=native_payload,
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
    )

    assert result.stop_reason == "native_task_success"
    assert result.error is None
    assert result.finish_result == native_payload
    assert result.stop_info is not None
    assert result.stop_info["category"] == "finish"
    assert len(_ScriptedCodex.thread_starts) == 0


@pytest.mark.asyncio
async def test_codex_stateless_observation_host_error_short_circuits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ObservationSnapshot.is_error short-circuits with stop_reason='host_error'."""
    from rpent.planner.stateless.observation import ObservationSnapshot

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    monkeypatch.setattr(
        codex_driver.ObservationCollector,
        "collect",
        lambda self: ObservationSnapshot(
            state=None,
            text="",
            is_error=True,
            error="camera stream unavailable",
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
    )

    assert result.stop_reason == "host_error"
    assert result.error == "camera stream unavailable"
    assert result.finish_result is None
    assert result.stop_info is not None
    assert result.stop_info["category"] == "error"
    assert result.stop_info["allow_new_session"] is False
    assert len(_ScriptedCodex.thread_starts) == 0


@pytest.mark.asyncio
async def test_codex_stateless_adapts_system_prompt_and_persists_adapted_text(
    tmp_path: Path,
) -> None:
    """adapt_stateless_system_prompt(..., transport='codex') is applied and written to system_prompt.txt."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='adapted')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _token_usage_event(inp=50, out=10, reasoning=3)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    raw_prompt = "Submit at most one `python(code)` tool call per turn."
    result = await run_stateless_codex(
        system_prompt=raw_prompt,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
    )

    assert result.stop_reason == "finish"
    saved_prompt = (tmp_path / "stateless" / "system_prompt.txt").read_text(
        encoding="utf-8"
    )
    assert "tools.mcp__rpent__python(code)" in saved_prompt
    assert _ScriptedCodex.thread_starts[0]["base_instructions"] == saved_prompt
    assert result.stats["reasoning_output_tokens"] == 3
    assert result.stats["total_reasoning_output_tokens"] == 3


@pytest.mark.asyncio
async def test_codex_stateless_dashboard_interaction_stop_event_cancels_run(
    tmp_path: Path,
) -> None:
    """dashboard_interaction stop_event / task_replacement_requested cancels run cleanly."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    stop_ev = asyncio.Event()
    stop_ev.set()
    interaction = SimpleNamespace(stop_event=stop_ev)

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
        dashboard_interaction=interaction,
    )

    assert result.stop_reason == "cancelled"
    assert result.error is None
    assert len(_ScriptedCodex.thread_starts) == 0


@pytest.mark.asyncio
async def test_codex_stateless_fail_closed_propagates_to_prompt_renderer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """fail_closed=True is forwarded to render_history_first_prompt."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    seen_fail_closed: list[bool] = []
    orig_render = codex_driver.render_history_first_prompt

    def _spy_render(*args: Any, **kwargs: Any) -> str:
        seen_fail_closed.append(bool(kwargs.get("fail_closed", False)))
        return orig_render(*args, **kwargs)

    monkeypatch.setattr(codex_driver, "render_history_first_prompt", _spy_render)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='ok')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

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
        fail_closed=True,
    )

    assert result.stop_reason == "finish"
    assert seen_fail_closed == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_mode",
    [
        "post_interrupt_timeout",
        "missing_turn_completed",
        "turn_failed",
        "stream_error",
    ],
)
async def test_codex_stateless_does_not_execute_accepted_code_on_unconfirmed_or_failed_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str
) -> None:
    """Accepted code must NOT execute when turn lacks confirmed error-free terminal state."""
    if failure_mode == "post_interrupt_timeout":
        monkeypatch.setattr(codex_driver, "_POST_INTERRUPT_TIMEOUT_S", 0.05)

    policy_tools, _ = _make_stateless_toolkit(
        tmp_path / failure_mode, include_image=False
    )
    code = "robo.move_arm()\nrobo.finish(status='success', summary='ran')"

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            if failure_mode == "post_interrupt_timeout":
                await asyncio.sleep(5.0)
            elif failure_mode == "missing_turn_completed":
                return
            elif failure_mode == "turn_failed":
                yield {
                    "method": "turn/completed",
                    "payload": {
                        "turn": {
                            "id": "turn_fail",
                            "status": "failed",
                            "error": {"message": "upstream failure after accept"},
                        }
                    },
                }
            elif failure_mode == "stream_error":
                yield {
                    "method": "error",
                    "payload": {
                        "will_retry": False,
                        "message": "fatal stream error after accept",
                    },
                }
                yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path / failure_mode,
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(max_retries=2),
    )

    assert result.stop_reason == "planner_error"
    assert result.stats["cells_executed"] == 0
    assert result.stats["tool_calls"] == 0
    assert result.stats["retries_used"] == 0
    assert policy_tools.last_cell_record is None
    assert result.finish_result is None
    assert result.stop_info is not None
    assert result.stop_info["category"] == "error"
    assert result.stop_info["allow_new_session"] is False
    assert result.stop_info["result_delivery_complete"] is False


@pytest.mark.asyncio
async def test_codex_stateless_execute_tool_error_cancelled_and_execution_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inspect execute_tool ToolResult errors/cancellations and propagate execution_uncertain."""
    from rpent.planner.stateless.observation import ObservationSnapshot
    from rpent.tools.base import ToolResult

    # 1. execute_tool returns is_error=True + policy_tools.execution_uncertain=True.
    policy_err, _ = _make_stateless_toolkit(tmp_path / "err", include_image=False)
    monkeypatch.setattr(
        policy_err,
        "execute_tool",
        lambda name, args: ToolResult(
            data={"error": "hardware driver fault"},
            execution_uncertain=True,
        ),
    )

    def handle_ok(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.move(dx=0.1, dy=0.0)"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_ok)
    res_err = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_err,
        max_turns=3,
        output_dir=tmp_path / "err",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
    )
    assert res_err.stop_reason == "host_error"
    assert res_err.error == "hardware driver fault"
    assert res_err.stats["turns_used"] == 1
    assert res_err.stop_info is not None
    assert res_err.stop_info["execution_certain"] is False
    assert res_err.stop_info["allow_new_session"] is False
    assert res_err.stop_info["result_delivery_complete"] is False

    # 2. execute_tool returns tool_cancelled + policy_tools.execution_uncertain property True.
    policy_cancel, _ = _make_stateless_toolkit(tmp_path / "cancel", include_image=False)
    policy_cancel._execution_uncertain = True
    monkeypatch.setattr(
        policy_cancel,
        "execute_tool",
        lambda name, args: ToolResult(
            data={"code": "tool_cancelled", "interrupted": True, "error": "cancelled"}
        ),
    )
    res_cancel = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_cancel,
        max_turns=3,
        output_dir=tmp_path / "cancel",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
    )
    assert res_cancel.stop_reason == "cancelled"
    assert res_cancel.error is None
    assert res_cancel.stop_info is not None
    assert res_cancel.stop_info["category"] == "cancelled"
    assert res_cancel.stop_info["execution_certain"] is False
    assert res_cancel.stop_info["process_interrupted"] is True

    # 3. snapshot.cancelled=True and snapshot.native_stop_reason are consumed.
    policy_snap, _ = _make_stateless_toolkit(tmp_path / "snap", include_image=False)
    monkeypatch.setattr(
        codex_driver.ObservationCollector,
        "collect",
        lambda self: ObservationSnapshot(
            state={},
            text="cancelled",
            cancelled=True,
        ),
    )
    res_snap_cancel = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_snap,
        max_turns=3,
        output_dir=tmp_path / "snap",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
    )
    assert res_snap_cancel.stop_reason == "cancelled"
    assert res_snap_cancel.stop_info is not None
    assert res_snap_cancel.stop_info["process_interrupted"] is True

    monkeypatch.setattr(
        codex_driver.ObservationCollector,
        "collect",
        lambda self: ObservationSnapshot(
            state={},
            text="unknown state",
            native_finish={"_finish": True, "stop_reason": "execution_state_unknown"},
            native_stop_reason="execution_state_unknown",
            execution_uncertain=True,
        ),
    )
    res_snap_native = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_snap,
        max_turns=3,
        output_dir=tmp_path / "snap_native",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
    )
    assert res_snap_native.stop_reason == "execution_state_unknown"
    assert res_snap_native.stop_info is not None
    assert res_snap_native.stop_info["execution_certain"] is False
    assert res_snap_native.stop_info["allow_new_session"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_source",
    [
        "input_queue_eof",
        "dashboard_interrupt",
        "dashboard_replacement",
        "dashboard_finalization_cancelled",
    ],
)
async def test_codex_stateless_realtime_cancel_interrupts_inflight_turn(
    tmp_path: Path, cancel_source: str
) -> None:
    """input_queue EOF and dashboard_interaction signals cancel an in-flight turn immediately."""
    import time as _time

    policy_tools, _ = _make_stateless_toolkit(
        tmp_path / cancel_source, include_image=False
    )
    stream_started = asyncio.Event()

    def handle_hang(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def hang_stream() -> AsyncIterator[dict[str, Any]]:
            stream_started.set()
            await asyncio.sleep(30.0)
            yield {}  # pragma: no cover

        return _ScriptedTurn(hang_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_hang)

    iq: queue.Queue[str | None] | None = None
    interaction: Any = None
    interrupt_flag = [False]
    if cancel_source == "input_queue_eof":
        iq = queue.Queue()
    elif cancel_source == "dashboard_interrupt":
        interaction = SimpleNamespace(
            claim_interrupt_request=lambda: interrupt_flag[0],
        )
    elif cancel_source == "dashboard_replacement":
        interaction = SimpleNamespace(task_replacement_requested=False)
    elif cancel_source == "dashboard_finalization_cancelled":
        interaction = SimpleNamespace(task_finalization_cancelled=False)

    async def _trigger() -> None:
        await asyncio.wait_for(stream_started.wait(), timeout=2.0)
        if cancel_source == "input_queue_eof":
            assert iq is not None
            iq.put(None)
        elif cancel_source == "dashboard_interrupt":
            interrupt_flag[0] = True
        elif cancel_source == "dashboard_replacement":
            interaction.task_replacement_requested = True
        elif cancel_source == "dashboard_finalization_cancelled":
            interaction.task_finalization_cancelled = True

    started = _time.monotonic()
    trigger_task = asyncio.create_task(_trigger())
    try:
        result = await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=3,
            output_dir=tmp_path / cancel_source,
            dashboard_events=NullDashboardEventSink(),
            thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
            turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
            timeout_s=30.0,
            no_images=True,
            input_queue=iq,
            dashboard_interaction=interaction,
        )
    finally:
        await trigger_task

    elapsed = _time.monotonic() - started
    assert elapsed < 2.0, f"expected immediate cancel, took {elapsed:.2f}s"
    assert result.stop_reason == "cancelled"
    assert result.error is None
    assert result.stop_info is not None
    assert result.stop_info["category"] == "cancelled"
    assert result.stop_info["process_interrupted"] is True


@pytest.mark.asyncio
async def test_codex_stateless_close_codex_timeout_fails_closed_without_spawning_second_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If _close_codex() fails/times out during _reset_runtime(), fail closed without spawning a 2nd Codex."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_transient(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def fail_stream() -> AsyncIterator[dict[str, Any]]:
            raise TransportClosedError("transient disconnect")
            yield {}  # pragma: no cover

        return _ScriptedTurn(fail_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_transient)

    async def _always_fail_close(codex: Any, *, timeout_s: float = 5.0) -> bool:
        del codex, timeout_s
        return False

    monkeypatch.setattr(codex_driver, "_close_codex", _always_fail_close)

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
        retry_budget=_fast_retry_budget(max_retries=2),
    )

    assert result.stop_reason == "planner_error"
    assert result.error is not None
    assert "failed to close cleanly" in result.error
    assert result.stop_info is not None
    assert result.stop_info["cleanup_complete"] is False
    assert result.stop_info["allow_new_session"] is False
    assert len(_ScriptedCodex.instances) == 1


@pytest.mark.asyncio
async def test_codex_stateless_finish_result_custom_stop_reason_and_stop_info_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Custom stop_reason on finish_result is preserved and stop_info enforces safe flags."""
    from rpent.tools.base import ToolResult

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def _custom_execute(name: str, args: dict[str, Any]) -> ToolResult:
        del name, args
        policy_tools._terminal_finish_result = {
            "_finish": True,
            "status": "unknown",
            "stop_reason": "execution_state_unknown",
        }
        return ToolResult(data=policy_tools._terminal_finish_result)

    monkeypatch.setattr(policy_tools, "execute_tool", _custom_execute)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='unknown')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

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
    )

    assert result.stop_reason == "execution_state_unknown"
    assert result.stop_info is not None
    assert result.stop_info["reason"] == "execution_state_unknown"
    assert result.stop_info["category"] == "error"
    assert result.stop_info["allow_new_session"] is False
    assert result.stop_info["result_delivery_complete"] is False
    assert result.stop_info["cleanup_complete"] is True
    assert result.stop_info["process_interrupted"] is False
    assert result.stop_info["execution_certain"] is False
    assert result.stop_info["error_preceded_cancel"] is True
    assert result.finish_result is None


def test_codex_stateless_default_turn_timeout_and_wall_timeout_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """DEFAULT_TURN_TIMEOUT_S is 1800.0, validates CODEX_TIMEOUT_S, and timeout_s=None disables wall cap."""
    import logging

    assert codex_driver.DEFAULT_TURN_TIMEOUT_S == 1800.0
    monkeypatch.delenv("CODEX_TIMEOUT_S", raising=False)
    assert codex_driver._default_turn_timeout_s() == 1800.0

    for bad_val in ("nan", "inf", "-inf", "0", "-10", "not-a-float"):
        caplog.clear()
        monkeypatch.setenv("CODEX_TIMEOUT_S", bad_val)
        with caplog.at_level(logging.WARNING, logger="stateless.codex_driver"):
            assert codex_driver._default_turn_timeout_s() == 1800.0
        assert any(
            "Ignoring invalid CODEX_TIMEOUT_S" in rec.getMessage()
            and repr(bad_val) in rec.getMessage()
            for rec in caplog.records
        )

    monkeypatch.setenv("CODEX_TIMEOUT_S", "900.5")
    assert codex_driver._default_turn_timeout_s() == 900.5
    monkeypatch.delenv("CODEX_TIMEOUT_S", raising=False)

    planner = CodexPlanner(
        output_dir=str(tmp_path),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        timeout_s=None,
    )
    assert planner._timeout_s is None

    captured_budgets: list[RetryBudget] = []
    orig_retry = codex_driver.run_with_transient_retries

    async def _spy_retry(operation: Any, *, budget: RetryBudget, **kwargs: Any) -> Any:
        captured_budgets.append(budget)
        return await orig_retry(operation, budget=budget, **kwargs)

    monkeypatch.setattr(codex_driver, "run_with_transient_retries", _spy_retry)

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='ok')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
    )
    assert result.stop_reason == "finish"
    assert len(captured_budgets) == 1
    assert captured_budgets[0].wall_timeout_s is None
    assert captured_budgets[0].turn_timeout_s == 1800.0


@pytest.mark.asyncio
async def test_codex_stateless_cancel_during_blocking_observe_does_not_freeze_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling while collector.collect() blocks triggers cancel_active_and_wait() promptly."""
    import threading
    import time as _time

    from rpent.planner.base import PlannerCancellation
    from rpent.planner.stateless.observation import ObservationSnapshot

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    collect_entered = threading.Event()
    unblock_collect = threading.Event()
    cancel_calls = 0

    def _cancel_active() -> None:
        nonlocal cancel_calls
        cancel_calls += 1
        unblock_collect.set()

    policy_tools.cancel_active_and_wait = _cancel_active  # type: ignore[method-assign]

    def _blocking_collect(self: Any) -> ObservationSnapshot:
        collect_entered.set()
        unblock_collect.wait(timeout=5.0)
        return ObservationSnapshot(state={}, text="cancelled", cancelled=True)

    monkeypatch.setattr(codex_driver.ObservationCollector, "collect", _blocking_collect)

    cancellation = PlannerCancellation()

    async def _cancel_soon() -> None:
        await asyncio.to_thread(collect_entered.wait, 2.0)
        cancellation.cancel()

    started = _time.monotonic()
    cancel_task = asyncio.create_task(_cancel_soon())
    try:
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
            cancellation=cancellation,
        )
    finally:
        await cancel_task

    elapsed = _time.monotonic() - started
    assert elapsed < 2.0, f"expected prompt cancel during observe, took {elapsed:.2f}s"
    assert result.stop_reason == "cancelled"
    assert result.error is None
    assert result.finish_result is None
    assert cancel_calls >= 1
    turn_json = tmp_path / "stateless" / "turn_0001.json"
    assert turn_json.is_file()
    assert (
        json.loads(turn_json.read_text(encoding="utf-8"))["stop_reason"] == "cancelled"
    )


def test_codex_planner_solve_forwards_pre_cancelled_and_mid_turn_cancellation(
    tmp_path: Path,
) -> None:
    """CodexPlanner.solve() handles pre-cancelled and mid-turn PlannerCancellation cleanly."""
    import threading

    from rpent.planner.base import PlannerCancellation

    # 1. Pre-cancelled returns PlannerResult(stop_reason="cancelled") without raising CancelledError.
    policy_pre, _ = _make_stateless_toolkit(tmp_path / "pre", include_image=False)
    pre_cancel = PlannerCancellation()
    pre_cancel.cancel()
    planner_pre = CodexPlanner(
        output_dir=str(tmp_path / "pre"),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        no_images=True,
    )
    res_pre = planner_pre.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_pre,
        max_turns=2,
        cancellation=pre_cancel,
    )
    assert res_pre.stop_reason == "cancelled"
    assert res_pre.error is None
    assert res_pre.finish_result is None
    assert len(_ScriptedCodex.thread_starts) == 0

    # 2. Mid-turn cancellation drains partial tokenUsage/turn/completed and writes turn_0001.json.
    _ScriptedCodex.instances.clear()
    _ScriptedCodex.thread_starts.clear()
    _ScriptedCodex.turn_counter = 0
    policy_mid, _ = _make_stateless_toolkit(tmp_path / "mid", include_image=False)
    mid_cancel = PlannerCancellation()
    interrupted_ev = threading.Event()
    stream_started_ev = threading.Event()

    class _DrainableTurn(_ScriptedTurn):
        async def interrupt(self) -> None:
            interrupted_ev.set()
            await super().interrupt()

    def handle_mid(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def stream() -> AsyncIterator[dict[str, Any]]:
            stream_started_ev.set()
            while not interrupted_ev.is_set():
                await asyncio.sleep(0.01)
            yield _token_usage_event(inp=77, cached=11, out=22, reasoning=3)
            yield _turn_completed_event("interrupted")

        return _DrainableTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_mid)

    def _trigger_mid_cancel() -> None:
        assert stream_started_ev.wait(timeout=2.0)
        mid_cancel.cancel()

    canceller = threading.Thread(target=_trigger_mid_cancel, daemon=True)
    canceller.start()
    planner_mid = CodexPlanner(
        output_dir=str(tmp_path / "mid"),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        no_images=True,
    )
    try:
        res_mid = planner_mid.solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_mid,
            max_turns=2,
            cancellation=mid_cancel,
        )
    finally:
        canceller.join(timeout=2.0)

    assert res_mid.stop_reason == "cancelled"
    assert res_mid.error is None
    assert res_mid.finish_result is None
    assert res_mid.stats["total_input_tokens"] == 77
    assert res_mid.stats["total_output_tokens"] == 22
    turn_meta = json.loads(
        (tmp_path / "mid" / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn_meta["stop_reason"] == "cancelled"
    assert turn_meta["usage"]["input_tokens"] == 77
    assert turn_meta["usage"]["output_tokens"] == 22


@pytest.mark.asyncio
async def test_codex_stateless_post_accept_timeout_preserves_cleanup_incomplete_and_non_retryable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Post-accept turn timeout is handled internally (not preempted by outer wait_for)."""
    monkeypatch.setattr(codex_driver, "_POST_ACCEPT_ITEM_WAIT_S", 5.0)
    monkeypatch.setattr(codex_driver, "_POST_INTERRUPT_TIMEOUT_S", 0.05)
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp("robo.move_arm()")
            # Hang after MCP accept until turn_timeout_s and post-interrupt window expire.
            await asyncio.sleep(5.0)
            yield {}  # pragma: no cover

        return _ScriptedTurn(stream)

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
        retry_budget=_fast_retry_budget(max_retries=2, turn_timeout_s=0.08),
    )

    assert result.stop_reason == "planner_error"
    assert result.error is not None
    assert "post-accept interrupt timed out" in result.error
    assert result.stats["retries_used"] == 0
    assert result.stats["cells_executed"] == 0
    assert result.stop_info is not None
    assert result.stop_info["cleanup_complete"] is False
    assert result.stop_info["error_preceded_cancel"] is True


@pytest.mark.asyncio
async def test_codex_stateless_item_completed_verifies_accepted_arguments(
    tmp_path: Path,
) -> None:
    """Only item/completed with arguments == gate.accepted_args confirms and interrupts."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    interrupt_at_stage: list[str] = []
    stage = ["init"]

    class _StageTurn(_ScriptedTurn):
        async def interrupt(self) -> None:
            interrupt_at_stage.append(stage[0])
            await super().interrupt()

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='matched')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            stage[0] = "after_mcp_submit"
            _submit_via_mcp(code)
            yield _token_usage_event(inp=50, out=10)
            stage[0] = "after_mismatched_item"
            yield _mcp_python_completed_event("robo.move_arm()")
            stage[0] = "after_matching_item"
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _StageTurn(stream)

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
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "finish"
    assert interrupt_at_stage == ["after_matching_item"]


@pytest.mark.asyncio
async def test_codex_stateless_cell_id_aligned_with_history_and_usage_accumulated_across_retries(
    tmp_path: Path,
) -> None:
    """cell_id uses 6-digit history cell index (after no-code turn) and turn usage sums retries."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    receipts: list[dict[str, Any]] = []

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        # Attempt 1 (turn 1): plain no-code response -> no cell executed.
        if turn_num == 1:

            async def no_code_stream() -> AsyncIterator[dict[str, Any]]:
                yield _token_usage_event(inp=30, out=5)
                yield {
                    "method": "item/completed",
                    "payload": {
                        "item": {"type": "agentMessage", "text": "thinking first"}
                    },
                }
                yield _turn_completed_event("completed")

            return _ScriptedTurn(no_code_stream)

        # Attempt 2 (turn 2, attempt 1): emits partial usage then transient failure.
        if turn_num == 2:

            async def retry_fail_stream() -> AsyncIterator[dict[str, Any]]:
                yield _token_usage_event(inp=100, cached=10, out=20, reasoning=4)
                raise TransportClosedError("transient mid-turn drop")

            return _ScriptedTurn(retry_fail_stream)

        # Attempt 3 (turn 2, attempt 2): succeeds with first executed cell -> cell_000001.
        code = "robo.finish(status='success', summary='aligned')"

        async def ok_stream() -> AsyncIterator[dict[str, Any]]:
            rec = _submit_via_mcp(code)
            receipts.append(rec.to_dict())
            yield _token_usage_event(inp=120, cached=15, out=25, reasoning=6)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(ok_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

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
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "finish"
    assert len(receipts) == 1
    # Turn 2 is the first executed cell, so cell_id must be cell_000001 (not cell_000002).
    assert receipts[0]["cell_id"] == "cell_000001"
    assert receipts[0]["planner_turn"] == 2

    turn2_meta = json.loads(
        (tmp_path / "stateless" / "turn_0002.json").read_text(encoding="utf-8")
    )
    assert turn2_meta["cell_id"] == "cell_000001"
    # Usage on turn 2 accumulates both retry attempt 1 (100/10/20/4) and attempt 2 (120/15/25/6).
    assert turn2_meta["usage"] == {
        "input_tokens": 220,
        "cached_input_tokens": 25,
        "output_tokens": 45,
        "reasoning_output_tokens": 10,
    }


@pytest.mark.asyncio
async def test_codex_stateless_clears_finish_result_on_cancelled_and_host_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """finish_result is forced to None on cancelled and host_error even if policy_tools recorded one."""
    from rpent.tools.base import ToolResult

    # 1. host_error (e.g. during observation collection) clears stale finish_result
    # and sets error_preceded_cancel=True.
    policy_err, _ = _make_stateless_toolkit(tmp_path / "host_err", include_image=False)
    policy_err._terminal_finish_result = {
        "_finish": True,
        "status": "success",
        "summary": "stale",
    }

    def _err_collect(self: Any) -> Any:
        return SimpleNamespace(
            images=(),
            is_error=True,
            error="driver fault",
            native_finish=None,
        )

    with monkeypatch.context() as mp:
        mp.setattr(codex_driver.ObservationCollector, "collect", _err_collect)
        res_err = await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_err,
            max_turns=2,
            output_dir=tmp_path / "host_err",
            dashboard_events=NullDashboardEventSink(),
            thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
            turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
            no_images=True,
        )
    assert res_err.stop_reason == "host_error"
    assert res_err.finish_result is None
    assert res_err.stop_info is not None
    assert res_err.stop_info["error_preceded_cancel"] is True

    # 2. cancelled clears finish_result.
    def handle_ok(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.move_arm()"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_ok)
    policy_cancel, _ = _make_stateless_toolkit(
        tmp_path / "cancel_fin", include_image=False
    )

    def _cancel_with_finish(name: str, args: dict[str, Any]) -> ToolResult:
        del name, args
        policy_cancel._terminal_finish_result = {
            "_finish": True,
            "status": "success",
            "summary": "stale",
        }
        return ToolResult(
            data={"code": "tool_cancelled", "interrupted": True, "error": "cancelled"}
        )

    monkeypatch.setattr(policy_cancel, "execute_tool", _cancel_with_finish)
    res_cancel = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_cancel,
        max_turns=2,
        output_dir=tmp_path / "cancel_fin",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
    )
    assert res_cancel.stop_reason == "cancelled"
    assert res_cancel.finish_result is None


@pytest.mark.asyncio
async def test_codex_stateless_cancel_active_and_wait_false_marks_cleanup_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cancel_active_and_wait() returning False propagates to stop_info['cleanup_complete']=False."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    monkeypatch.setattr(policy_tools, "cancel_active_and_wait", lambda: False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='done')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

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
    )

    assert result.stop_info is not None
    assert result.stop_info["cleanup_complete"] is False


@pytest.mark.asyncio
async def test_codex_stateless_unreaped_cell_worker_marks_uncertain_and_closes_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unreaped cell worker on cancel marks execution_certain=False and runs bounded close()."""
    import contextlib
    import threading

    from rpent.planner.base import PlannerCancellation
    from rpent.tools.base import ToolResult

    monkeypatch.setattr(codex_driver, "_CLEANUP_TIMEOUT_S", 0.05)

    started = threading.Event()
    release = threading.Event()
    close_calls: list[bool] = []
    unreaped_at_close: list[bool] = []
    orig_cls = codex_driver.StatelessCodePolicyTools

    class _SlowCancelPolicyTools(orig_cls):  # type: ignore[misc,valid-type]
        def execute_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
            del name, arguments
            started.set()
            release.wait(timeout=2.0)
            return ToolResult(data={"ok": True})

        def cancel_active_and_wait(self) -> bool:
            return False

        def close(self) -> None:
            close_calls.append(True)
            unreaped_at_close.append(bool(self._worker_unreaped))
            super().close()

    monkeypatch.setattr(
        codex_driver, "StatelessCodePolicyTools", _SlowCancelPolicyTools
    )

    raw_toolkit = _FakeRobotToolkit(state=_FakeEnvState(include_image=False))
    resume_calls_count = 0
    orig_resume_calls = raw_toolkit.resume_calls

    def _track_resume_calls() -> None:
        nonlocal resume_calls_count
        resume_calls_count += 1
        orig_resume_calls()

    monkeypatch.setattr(raw_toolkit, "resume_calls", _track_resume_calls)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.move_arm()"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)
    cancellation = PlannerCancellation()

    async def _cancel_once_started() -> None:
        while not started.is_set():
            await asyncio.sleep(0.01)
        cancellation.cancel()

    canceller = asyncio.create_task(_cancel_once_started())
    try:
        result = await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=raw_toolkit,
            max_turns=2,
            output_dir=tmp_path / "run",
            dashboard_events=NullDashboardEventSink(),
            thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
            turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
            no_images=True,
            cancellation=cancellation,
        )
    finally:
        release.set()
        if not canceller.done():
            canceller.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await canceller

    assert result.stop_reason == "cancelled"
    assert result.stop_info is not None
    assert result.stop_info["cleanup_complete"] is False
    assert result.stop_info["execution_certain"] is False
    assert close_calls == [True]
    assert unreaped_at_close == [True]
    assert resume_calls_count >= 1


@pytest.mark.asyncio
async def test_codex_stateless_budget_and_wall_stops_preserve_error_none_and_artifacts(
    tmp_path: Path,
) -> None:
    """token_window_exceeded and clean wall_budget_exhausted keep result.error=None, save turn/report elapsed_s."""
    import time as _time

    from rpent.planner.stop import resolve_stop_info

    # 1. token_window_exceeded
    policy_tok, _ = _make_stateless_toolkit(tmp_path / "tok", include_image=False)
    res_tok = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tok,
        max_turns=3,
        output_dir=tmp_path / "tok",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        context_window=10,
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )
    assert res_tok.stop_reason == "token_window_exceeded"
    assert res_tok.error is None
    assert res_tok.stop_info is not None
    assert res_tok.stop_info["category"] == "budget"
    assert res_tok.stop_info["detail"]
    resolved_tok = resolve_stop_info(
        stop_info=res_tok.stop_info,
        reason=res_tok.stop_reason,
        error=res_tok.error,
        finish_result=res_tok.finish_result,
    )
    assert resolved_tok["category"] == "budget"
    report_tok = json.loads(
        (tmp_path / "tok" / "stateless" / "report.json").read_text(encoding="utf-8")
    )
    assert isinstance(report_tok["elapsed_s"], (int, float))
    assert report_tok["elapsed_s"] >= 0.0

    # 2. Pre-turn wall_budget_exhausted
    policy_wall, _ = _make_stateless_toolkit(tmp_path / "wall", include_image=False)
    expired_budget = RetryBudget(
        turn_timeout_s=10.0,
        wall_timeout_s=1.0,
        started=_time.monotonic() - 10.0,
        jitter=False,
    )
    res_wall = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_wall,
        max_turns=3,
        output_dir=tmp_path / "wall",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
        no_images=True,
        retry_budget=expired_budget,
    )
    assert res_wall.stop_reason == "wall_budget_exhausted"
    assert res_wall.error is None
    assert res_wall.stop_info is not None
    assert res_wall.stop_info["category"] == "timeout"
    assert res_wall.stop_info["detail"]
    resolved_wall = resolve_stop_info(
        stop_info=res_wall.stop_info,
        reason=res_wall.stop_reason,
        error=res_wall.error,
        finish_result=res_wall.finish_result,
    )
    assert resolved_wall["category"] == "timeout"
    turn1_path = tmp_path / "wall" / "stateless" / "turn_0001.json"
    assert turn1_path.is_file()
    turn1_data = json.loads(turn1_path.read_text(encoding="utf-8"))
    assert turn1_data["stop_reason"] == "wall_budget_exhausted"
    report_wall = json.loads(
        (tmp_path / "wall" / "stateless" / "report.json").read_text(encoding="utf-8")
    )
    assert isinstance(report_wall["elapsed_s"], (int, float))
    assert report_wall["elapsed_s"] >= 0.0


@pytest.mark.asyncio
async def test_codex_stateless_execution_state_unknown_sets_non_empty_error_and_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """execution_state_unknown populates non-empty result.error and stop_info['detail']."""
    from rpent.tools.base import ToolResult

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def _unknown_execute(name: str, args: dict[str, Any]) -> ToolResult:
        del name, args
        policy_tools._terminal_finish_result = {
            "_finish": True,
            "status": "unknown",
            "stop_reason": "execution_state_unknown",
            "summary": "Arm feedback lost mid-motion",
        }
        return ToolResult(data=policy_tools._terminal_finish_result)

    monkeypatch.setattr(policy_tools, "execute_tool", _unknown_execute)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.move_arm()"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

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
    )

    assert result.stop_reason == "execution_state_unknown"
    assert result.error == "Arm feedback lost mid-motion"
    assert result.stop_info is not None
    assert result.stop_info["execution_certain"] is False
    assert result.stop_info["detail"] == "Arm feedback lost mid-motion"


@pytest.mark.asyncio
async def test_codex_stateless_post_accept_stream_exception_preserves_cleanup_incomplete(
    tmp_path: Path,
) -> None:
    """Post-accept stream exception wraps cleanup_incomplete=True when finally interrupt fails."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    class _FailingInterruptTurn(_ScriptedTurn):
        async def interrupt(self) -> None:
            raise RuntimeError("interrupt RPC failed")

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.move_arm()"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            raise RuntimeError("stream crashed after accept")
            yield {}  # pragma: no cover

        return _FailingInterruptTurn(stream)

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
        retry_budget=_fast_retry_budget(max_retries=2),
    )

    assert result.stop_reason == "planner_error"
    assert result.error is not None
    assert "stream crashed after accept" in result.error
    assert result.stats["cells_executed"] == 0
    assert result.stats["retries_used"] == 0
    assert result.stop_info is not None
    assert result.stop_info["cleanup_complete"] is False


def test_pin_model_catalog_handles_oserror_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_pin_model_catalog catches OSError on mkdir/write_text and returns None."""
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "models_cache.json").write_text(
        json.dumps({"models": [{"slug": "gpt-5-codex"}]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    # Passing an existing regular file as output_dir makes mkdir/write_text raise OSError.
    blocked_output = tmp_path / "not_a_dir"
    blocked_output.write_text("file", encoding="utf-8")

    result = codex_driver._pin_model_catalog(blocked_output, "gpt-5-codex")
    assert result is None


def test_locked_mcp_server_concurrent_stop_during_blocking_start() -> None:
    """P1-03: stop() during blocking inner.start() returns promptly and start() reaps inner.stop()."""
    import threading
    import time

    start_entered = threading.Event()
    release_start = threading.Event()
    inner_stopped = threading.Event()

    class _SlowInner:
        def __init__(self) -> None:
            self.stop_calls = 0

        def start(self) -> str:
            start_entered.set()
            release_start.wait(timeout=5.0)
            return "http://127.0.0.1:12345/mcp/"

        def stop(self) -> bool:
            self.stop_calls += 1
            inner_stopped.set()
            return True

    inner = _SlowInner()
    locked = _LockedMcpServer(inner)
    start_error: list[BaseException] = []

    def _run_start() -> None:
        try:
            locked.start()
        except BaseException as exc:
            start_error.append(exc)

    start_thread = threading.Thread(target=_run_start)
    start_thread.start()
    assert start_entered.wait(timeout=2.0)

    t0 = time.monotonic()
    stop_ok = locked.stop(timeout_s=0.1)
    stop_elapsed = time.monotonic() - t0

    assert stop_ok is False
    assert stop_elapsed < 1.0

    release_start.set()
    start_thread.join(timeout=2.0)
    assert not start_thread.is_alive()
    assert inner_stopped.wait(timeout=1.0)
    assert inner.stop_calls == 1
    assert len(start_error) == 1
    assert isinstance(start_error[0], RuntimeError)
    assert "stopped during start" in str(start_error[0])


@pytest.mark.asyncio
async def test_codex_stateless_initial_ensure_runtime_respects_cancel_and_wall_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-04: initial _ensure_runtime() honors PlannerCancellation and pre-exhausted wall budget."""
    import threading
    import time

    from rpent.planner.base import PlannerCancellation

    # 1. PlannerCancellation during blocking startup interrupts promptly.
    start_entered = threading.Event()
    release_start = threading.Event()

    class _SlowStartMcpServer(_FakeMcpServer):
        def start(self) -> str:
            self.started = True
            start_entered.set()
            release_start.wait(timeout=5.0)
            return "http://127.0.0.1:0/mcp/"

        def stop(self) -> bool:
            self.stopped = True
            return True

    monkeypatch.setattr(codex_driver, "_CLEANUP_TIMEOUT_S", 0.15)
    monkeypatch.setattr(codex_driver, "HttpMcpServer", _SlowStartMcpServer)
    policy_tools, _ = _make_stateless_toolkit(tmp_path / "cancel", include_image=False)
    cancellation = PlannerCancellation()

    task = asyncio.create_task(
        run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path / "cancel",
            dashboard_events=NullDashboardEventSink(),
            thread_options={"cwd": str(tmp_path / "cancel"), "model": "fake-codex"},
            turn_options={"cwd": str(tmp_path / "cancel"), "model": "fake-codex"},
            no_images=True,
            cancellation=cancellation,
        )
    )
    assert await asyncio.to_thread(start_entered.wait, 2.0)
    t0 = time.monotonic()
    cancellation.cancel()
    result = await task
    elapsed = time.monotonic() - t0
    release_start.set()

    assert result.stop_reason == "cancelled"
    assert elapsed < 1.5
    assert result.stop_info is not None
    assert result.stop_info["cleanup_complete"] is False

    # 2. Pre-exhausted wall budget short-circuits before starting MCP server.
    _FakeMcpServer.instances.clear()
    policy_tools_wall, _ = _make_stateless_toolkit(
        tmp_path / "wall", include_image=False
    )
    exhausted_budget = RetryBudget(
        turn_timeout_s=10.0,
        wall_timeout_s=1.0,
        started=time.monotonic() - 10.0,
        backoffs_s=(0.0,),
        jitter=False,
    )
    result_wall = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools_wall,
        max_turns=2,
        output_dir=tmp_path / "wall",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path / "wall"), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path / "wall"), "model": "fake-codex"},
        no_images=True,
        retry_budget=exhausted_budget,
    )
    assert result_wall.stop_reason == "wall_budget_exhausted"
    assert len(_FakeMcpServer.instances) == 0
    assert (tmp_path / "wall" / "stateless" / "turn_0001.json").is_file()


@pytest.mark.asyncio
async def test_codex_stateless_cell_stop_source_external_vs_internal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-03: stop_source='external' cancels immediately; stop_source='internal' continues."""
    # 1. External stop_source immediately terminates as cancelled.
    policy_ext, _ = _make_stateless_toolkit(tmp_path / "ext", include_image=False)

    def _exec_external(name: str, args: dict[str, Any]) -> ToolResult:
        del name, args
        policy_ext._cells_in_turn = 1
        return ToolResult(
            data={"interrupted": True, "stop_source": "external", "code": "interrupted"}
        )

    monkeypatch.setattr(policy_ext, "execute_tool", _exec_external)

    def handle_ext(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.move_arm()"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_ext)
    res_ext = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_ext,
        max_turns=3,
        output_dir=tmp_path / "ext",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path / "ext"), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path / "ext"), "model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )
    assert res_ext.stop_reason == "cancelled"
    assert res_ext.stats["turns_used"] == 1
    assert res_ext.stop_info is not None
    assert res_ext.stop_info["process_interrupted"] is True

    # 2. Internal stop_source (recoverable worker crash) continues to turn 2.
    policy_int, _ = _make_stateless_toolkit(tmp_path / "int", include_image=False)
    orig_exec = policy_int.execute_tool
    calls = 0

    def _exec_internal_then_finish(name: str, args: dict[str, Any]) -> ToolResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            policy_int._cells_in_turn = 1
            return ToolResult(
                data={
                    "interrupted": True,
                    "stop_source": "internal",
                    "code": "worker_crashed",
                }
            )
        return orig_exec(name, args)

    monkeypatch.setattr(policy_int, "execute_tool", _exec_internal_then_finish)

    def handle_int(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        code = (
            "robo.move_arm()"
            if turn_num == 1
            else "robo.finish(status='success', summary='recovered')"
        )

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_int)
    res_int = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_int,
        max_turns=3,
        output_dir=tmp_path / "int",
        dashboard_events=NullDashboardEventSink(),
        thread_options={"cwd": str(tmp_path / "int"), "model": "fake-codex"},
        turn_options={"cwd": str(tmp_path / "int"), "model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )
    assert res_int.stop_reason == "finish"
    assert res_int.stats["turns_used"] == 2


@pytest.mark.asyncio
async def test_codex_stateless_collector_exception_returns_planner_error_and_persists_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-04: unexpected collector.collect() RuntimeError yields planner_error and persists turn+report."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def _boom(self: Any) -> Any:
        del self
        raise RuntimeError("camera disconnected")

    monkeypatch.setattr(codex_driver.ObservationCollector, "collect", _boom)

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
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "planner_error"
    assert result.error == "RuntimeError: camera disconnected"
    assert result.stop_info is not None
    assert result.stop_info["error_preceded_cancel"] is True
    turn_file = tmp_path / "stateless" / "turn_0001.json"
    report_file = tmp_path / "stateless" / "report.json"
    assert turn_file.is_file()
    assert report_file.is_file()
    turn_data = json.loads(turn_file.read_text(encoding="utf-8"))
    assert turn_data["stop_reason"] == "planner_error"
    assert turn_data["error"] == "RuntimeError: camera disconnected"


@pytest.mark.asyncio
async def test_turn_submission_gate_and_driver_invalid_attempts_exhausted(
    tmp_path: Path,
) -> None:
    """R1-12: 3 invalid submissions close gate, trigger callback, and stop with model_returned_without_code."""
    # 1. Direct gate unit check.
    exhausted_fired = 0

    def _on_exhausted() -> None:
        nonlocal exhausted_fired
        exhausted_fired += 1

    gate = _TurnSubmissionGate(max_invalid_attempts=3)
    gate.open(1, on_invalid_exhausted=_on_exhausted)
    for i in range(2):
        r = gate.submit({"code": "def broken(:"})
        assert r["accepted"] is False
        assert r["code"] == "invalid_submission"
        assert gate.is_open is True
        assert gate.invalid_attempts_exhausted is False
    r3 = gate.submit({"code": "def broken(:"})
    assert r3["accepted"] is False
    assert r3["code"] == "invalid_submission"
    assert r3.get("invalid_attempts_exhausted") is True
    assert gate.is_open is False
    assert gate.invalid_attempts_exhausted is True
    assert exhausted_fired == 1

    # 2. Full driver check.
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_invalid(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def stream() -> AsyncIterator[dict[str, Any]]:
            for _ in range(3):
                _submit_via_mcp("def bad_syntax(:")
            await asyncio.sleep(0.05)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_invalid)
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
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "model_returned_without_code"
    assert result.stop_info is not None
    assert result.stop_info["category"] == "error"
    assert result.stop_info["result_delivery_complete"] is False
    turn_data = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn_data["stop_reason"] == "model_returned_without_code"
    assert len(turn_data["submission_attempts"]) == 3


@pytest.mark.asyncio
async def test_codex_stateless_reset_runtime_failure_saves_turn_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-14: _reset_runtime() failure writes turn_0001.json before breaking."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    async def _fail_close(codex: Any, *, timeout_s: float = 5.0) -> bool:
        del codex, timeout_s
        return False

    monkeypatch.setattr(codex_driver, "_close_codex", _fail_close)
    monkeypatch.setattr(codex_driver, "_POST_INTERRUPT_TIMEOUT_S", 0.05)

    def handle_needs_reset(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def stream() -> AsyncIterator[dict[str, Any]]:
            for _ in range(3):
                _submit_via_mcp("def bad(:")
            # Hang so post-interrupt timeout sets needs_reset=True without turn/completed.
            await asyncio.sleep(5.0)
            yield {}  # pragma: no cover

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_needs_reset)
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
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "planner_error"
    turn_file = tmp_path / "stateless" / "turn_0001.json"
    assert turn_file.is_file()
    turn_data = json.loads(turn_file.read_text(encoding="utf-8"))
    assert turn_data["stop_reason"] == "planner_error"


@pytest.mark.asyncio
async def test_codex_stateless_reentrant_cancel_in_finally_completes_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-19: re-entrant task.cancel() during finally cleanup still runs all cleanup steps."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    cleanup_entered = asyncio.Event()
    cleanup_finished = False
    callback_cleared = False

    orig_set_cb = policy_tools.set_cell_callback

    def _track_set_cb(cb: Any) -> None:
        nonlocal callback_cleared
        if cb is None:
            callback_cleared = True
        orig_set_cb(cb)

    monkeypatch.setattr(policy_tools, "set_cell_callback", _track_set_cb)

    async def _slow_cancel_policy_tools(pt: Any, *, timeout_s: float = 5.0) -> bool:
        nonlocal cleanup_finished
        del pt, timeout_s
        cleanup_entered.set()
        await asyncio.sleep(0.05)
        cleanup_finished = True
        return True

    monkeypatch.setattr(codex_driver, "_cancel_policy_tools", _slow_cancel_policy_tools)

    def handle_hang(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def stream() -> AsyncIterator[dict[str, Any]]:
            await asyncio.sleep(5.0)
            yield {}  # pragma: no cover

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_hang)

    task = asyncio.create_task(
        run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            thread_options={"cwd": str(tmp_path), "model": "fake-codex"},
            turn_options={"cwd": str(tmp_path), "model": "fake-codex"},
            no_images=True,
            retry_budget=_fast_retry_budget(),
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.wait_for(cleanup_entered.wait(), timeout=2.0)
    # Re-entrant cancel while finally cleanup is in progress.
    task.cancel()
    result = await task

    assert result.stop_reason == "cancelled"
    assert cleanup_finished is True
    assert callback_cleared is True
    assert all(srv.stopped for srv in _FakeMcpServer.instances)


@pytest.mark.asyncio
async def test_codex_stateless_backfills_accepted_tool_call_id_from_item_completed(
    tmp_path: Path,
) -> None:
    """P2-13: item/completed id backfills gate.accepted_tool_call_id in submission and turn artifacts."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='tracked id')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            evt = _mcp_python_completed_event(code)
            evt["payload"]["item"]["id"] = "call_mcp_987"
            yield evt
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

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
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "finish"
    sub_meta = json.loads(
        (tmp_path / "stateless" / "submissions" / "turn_0001.json").read_text(
            encoding="utf-8"
        )
    )
    assert sub_meta["receipt"]["tool_call_id"] == "call_mcp_987"
    turn_data = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn_data["tool_call_id"] == "call_mcp_987"
    assert turn_data["submission_attempts"][0]["tool_call_id"] == "call_mcp_987"


@pytest.mark.asyncio
async def test_codex_stateless_cwd_backfill_and_no_duplicate_approval_override(
    tmp_path: Path,
) -> None:
    """P2-14: no duplicate default_tools_approval_mode override and cwd backfilled into options."""
    for sandbox in ("read-only", "workspace-write", "full-access"):
        cfg = build_stateless_codex_config(
            mcp_url="http://127.0.0.1:9999/mcp/",
            base_url=None,
            api_key=None,
            cwd=str(tmp_path),
            sandbox=sandbox,
        )
        matches = [
            item
            for item in cfg.config_overrides
            if item.startswith("mcp_servers.rpent.default_tools_approval_mode=")
        ]
        assert matches == ['mcp_servers.rpent.default_tools_approval_mode="approve"']

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    seen_turn_opts: list[dict[str, Any]] = []

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs
        seen_turn_opts.append(dict(turn_opts))
        code = "robo.finish(status='success', summary='cwd ok')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)
    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "finish"
    assert _ScriptedCodex.thread_starts[0]["cwd"] == str(tmp_path)
    assert seen_turn_opts[0]["cwd"] == str(tmp_path)


@pytest.mark.asyncio
async def test_codex_stateless_wall_budget_enforced_during_collect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-01: wall-clock budget interrupts slow observation collection and cancels policy tools."""
    import threading
    import time

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    collect_unblock = threading.Event()
    cancel_called = threading.Event()

    def _slow_collect(self: Any) -> Any:
        collect_unblock.wait(timeout=5.0)
        return SimpleNamespace(images=(), is_error=False, native_finish=None)

    def _cancel_active() -> bool:
        cancel_called.set()
        collect_unblock.set()
        return True

    monkeypatch.setattr(codex_driver.ObservationCollector, "collect", _slow_collect)
    monkeypatch.setattr(policy_tools, "cancel_active_and_wait", _cancel_active)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=RetryBudget(
            turn_timeout_s=5.0,
            wall_timeout_s=0.15,
            started=time.monotonic(),
            backoffs_s=(0.0,),
            jitter=False,
        ),
    )

    assert result.stop_reason == "wall_budget_exhausted"
    assert result.error is None
    assert result.stop_info is not None
    assert "observation collection" in str(result.stop_info.get("detail", ""))
    assert cancel_called.is_set()
    turn_data = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn_data["stop_reason"] == "wall_budget_exhausted"


@pytest.mark.asyncio
async def test_codex_stateless_wall_budget_enforced_during_cell_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-01: wall-clock budget interrupts slow cell execution and cancels policy tools."""
    import threading
    import time

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    cell_unblock = threading.Event()
    cancel_called = threading.Event()

    def _slow_execute(name: str, input_dict: dict[str, Any]) -> ToolResult:
        del name, input_dict
        cell_unblock.wait(timeout=5.0)
        return ToolResult(data={"stdout": "late"})

    def _cancel_active() -> bool:
        cancel_called.set()
        cell_unblock.set()
        return True

    monkeypatch.setattr(policy_tools, "execute_tool", _slow_execute)
    monkeypatch.setattr(policy_tools, "cancel_active_and_wait", _cancel_active)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.move_arm()"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=RetryBudget(
            turn_timeout_s=5.0,
            wall_timeout_s=0.25,
            started=time.monotonic(),
            backoffs_s=(0.0,),
            jitter=False,
        ),
    )

    assert result.stop_reason == "wall_budget_exhausted"
    assert result.error is None
    assert result.stop_info is not None
    assert "cell execution" in str(result.stop_info.get("detail", ""))
    assert cancel_called.is_set()
    turn_data = json.loads(
        (tmp_path / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn_data["stop_reason"] == "wall_budget_exhausted"


@pytest.mark.asyncio
async def test_codex_stateless_finish_verdict_with_error_takes_precedence_over_cell_is_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-02: finish verdict with error/is_error preserves finish_result and stop_reason='finish'."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def _finish_with_error(name: str, input_dict: dict[str, Any]) -> ToolResult:
        del name, input_dict
        verdict = {
            "_finish": True,
            "status": "failed",
            "summary": "object unreachable",
            "error": "grasp failed",
        }
        policy_tools._terminal_finish_result = verdict
        policy_tools._cells_in_turn = 1
        return ToolResult(data=verdict)

    monkeypatch.setattr(policy_tools, "execute_tool", _finish_with_error)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='failed', summary='object unreachable')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "finish"
    assert result.error is None
    assert result.finish_result is not None
    assert result.finish_result["status"] == "failed"
    assert result.finish_result["error"] == "grasp failed"


def test_is_codex_capacity_respects_non_retryable() -> None:
    """R2-03: _is_codex_capacity returns False when _CodexTurnError.non_retryable is True."""
    non_retryable_cap = codex_driver._CodexTurnError(
        "Model is at capacity",
        is_capacity=True,
        non_retryable=True,
    )
    assert codex_driver._is_codex_capacity(non_retryable_cap) is False

    retryable_cap = codex_driver._CodexTurnError(
        "Model is at capacity",
        is_capacity=True,
        non_retryable=False,
    )
    assert codex_driver._is_codex_capacity(retryable_cap) is True


@pytest.mark.asyncio
async def test_locked_mcp_server_stop_timeout_returns_false_while_starting() -> None:
    """R2-05 / P2-01: _LockedMcpServer.stop(timeout_s=...) waits timeout_s and returns False if still starting."""
    import threading

    entered_start = threading.Event()
    release_start = threading.Event()

    class _SlowStartServer:
        def __init__(self) -> None:
            self.stop_calls = 0

        def start(self) -> str:
            entered_start.set()
            release_start.wait(timeout=5.0)
            return "http://127.0.0.1:0/mcp/"

        def stop(self) -> bool:
            self.stop_calls += 1
            return True

    inner = _SlowStartServer()
    locked = _LockedMcpServer(inner)

    start_errors: list[BaseException] = []

    def _bg_start() -> None:
        try:
            locked.start()
        except BaseException as exc:
            start_errors.append(exc)

    t = threading.Thread(target=_bg_start, daemon=True)
    t.start()
    assert entered_start.wait(timeout=2.0)

    try:
        # While start() is still blocked, stop() must wait timeout_s and return False.
        ok = await codex_driver._stop_mcp_server(locked, timeout_s=0.05)
        assert ok is False
    finally:
        release_start.set()
        t.join(timeout=2.0)

    assert inner.stop_calls == 1
    assert len(start_errors) == 1


@pytest.mark.asyncio
async def test_run_stateless_codex_cleans_up_resources_on_setup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-06: setup failure before main loop still cleans up policy_tools, temp_dir, and threads."""
    closed_policy_tools: list[bool] = []
    fake_state = _FakeEnvState(include_image=False)
    raw_toolkit = _FakeRobotToolkit(state=fake_state)

    orig_init = StatelessCodePolicyTools.__init__

    def _tracking_init(self: Any, *args: Any, **kwargs: Any) -> None:
        orig_init(self, *args, **kwargs)
        orig_close = self.close

        def _tracked_close() -> None:
            closed_policy_tools.append(True)
            orig_close()

        self.close = _tracked_close

    monkeypatch.setattr(StatelessCodePolicyTools, "__init__", _tracking_init)

    def _boom_callback(self: Any, cb: Any) -> None:
        del cb
        raise RuntimeError("setup callback failure")

    monkeypatch.setattr(StatelessCodePolicyTools, "set_cell_callback", _boom_callback)

    in_q: queue.Queue[str | None] = queue.Queue()
    with pytest.raises(RuntimeError, match="setup callback failure"):
        await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=raw_toolkit,
            max_turns=2,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            cwd=None,
            input_queue=in_q,
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            retry_budget=_fast_retry_budget(),
        )

    assert closed_policy_tools == [True]


@pytest.mark.asyncio
async def test_execute_ephemeral_turn_closes_stream_iter_and_shields_cleanup(
    tmp_path: Path,
) -> None:
    """R2-06: _execute_ephemeral_turn closes stream_iter.aclose() even on cancellation."""
    aclose_called = False
    interrupt_called = False
    started = asyncio.Event()

    class _TrackedAsyncStream:
        def __aiter__(self) -> _TrackedAsyncStream:
            return self

        async def __anext__(self) -> dict[str, Any]:
            started.set()
            await asyncio.sleep(10.0)
            raise StopAsyncIteration

        async def aclose(self) -> None:
            nonlocal aclose_called
            aclose_called = True

    class _TrackedTurnHandle:
        id = "turn_aclose"

        def stream(self) -> _TrackedAsyncStream:
            return _TrackedAsyncStream()

        async def interrupt(self) -> None:
            nonlocal interrupt_called
            interrupt_called = True

    class _TrackedThread:
        id = "thread_aclose"

        async def turn(self, inputs: Any, **opts: Any) -> _TrackedTurnHandle:
            del inputs, opts
            return _TrackedTurnHandle()

    class _TrackedCodex:
        async def thread_start(self, **opts: Any) -> _TrackedThread:
            del opts
            return _TrackedThread()

    gate = _TurnSubmissionGate()
    recorder = codex_driver._StatelessRecorder(
        dashboard_events=NullDashboardEventSink()
    )
    out_path = tmp_path / "out.txt"
    raw_path = tmp_path / "raw.jsonl"
    with out_path.open("w") as out_f, raw_path.open("w") as raw_f:
        task = asyncio.create_task(
            codex_driver._execute_ephemeral_turn(
                codex=_TrackedCodex(),
                turn=1,
                next_cell_index=1,
                gate=gate,
                system_prompt=SYSTEM_PROMPT,
                turn_inputs=[],
                thread_options={},
                turn_options={},
                recorder=recorder,
                attempt_timeout_s=5.0,
                output_file=out_f,
                raw_file=raw_f,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert aclose_called is True
    assert interrupt_called is True


@pytest.mark.asyncio
async def test_watch_input_queue_warns_and_emits_on_non_none_message(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """R2-07: non-None input_queue message logs warning and emits dashboard event; None still cancels."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    emitted: list[Any] = []

    class _CapturingSink:
        enabled = True

        def emit(self, event: Any) -> None:
            emitted.append(event)

    in_q: queue.Queue[str | None] = queue.Queue()
    in_q.put("follow up user message")

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def stream() -> AsyncIterator[dict[str, Any]]:
            # Wait briefly so the input_queue watcher processes the non-None message,
            # then send None to trigger cancellation.
            for _ in range(40):
                if emitted:
                    break
                await asyncio.sleep(0.02)
            in_q.put(None)
            await asyncio.sleep(5.0)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    with caplog.at_level("WARNING"):
        result = await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path,
            dashboard_events=_CapturingSink(),
            cwd=str(tmp_path),
            input_queue=in_q,
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            retry_budget=_fast_retry_budget(),
        )

    assert result.stop_reason == "cancelled"
    assert any(
        "does not support follow-up input" in rec.getMessage() for rec in caplog.records
    )
    assert any(
        isinstance(evt, TranscriptEvent)
        and "does not support follow-up input" in str(evt.payload.get("text", ""))
        for evt in emitted
    )


def test_build_stateless_codex_config_removed_code_timeout_s_and_turn_timeout_constant(
    tmp_path: Path,
) -> None:
    """R2-09 & R2-18: dead code_timeout_s removed; DEFAULT_CODEX_TURN_TIMEOUT_S alias preserved."""
    assert codex_driver.DEFAULT_CODEX_TURN_TIMEOUT_S == 1800.0
    assert (
        codex_driver.DEFAULT_TURN_TIMEOUT_S == codex_driver.DEFAULT_CODEX_TURN_TIMEOUT_S
    )
    with pytest.raises(TypeError):
        build_stateless_codex_config(  # type: ignore[call-arg]
            mcp_url="http://127.0.0.1:9999/mcp/",
            base_url=None,
            api_key=None,
            cwd=str(tmp_path),
            code_timeout_s=120.0,
        )


def test_is_completed_rpent_python_call_accepts_pydantic_model_arguments() -> None:
    """P2-02: _is_completed_rpent_python_call normalizes non-str/non-Mapping arguments via jsonable()."""

    class _FakePydanticArgs:
        def __init__(self, code: str) -> None:
            self._code = code

        def model_dump(self, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            return {"code": self._code}

    item = {
        "type": "mcpToolCall",
        "server": "rpent",
        "tool": "python",
        "status": "completed",
        "arguments": _FakePydanticArgs("x = 1"),
    }
    assert (
        codex_driver._is_completed_rpent_python_call(
            item, expected_args={"code": "x = 1"}
        )
        is True
    )
    assert (
        codex_driver._is_completed_rpent_python_call(
            item, expected_args={"code": "x = 2"}
        )
        is False
    )


@pytest.mark.asyncio
async def test_codex_stateless_startup_failure_does_not_raise_file_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3-01: startup failure during _ensure_runtime returns planner_error without FileNotFoundError."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    class _FailingStartMcpServer(_FakeMcpServer):
        def start(self) -> str:
            raise RuntimeError("mcp bind failed")

    monkeypatch.setattr(codex_driver, "HttpMcpServer", _FailingStartMcpServer)

    out_path = tmp_path / "codex_startup_fail.log"
    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        output_path=out_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "planner_error"
    assert result.error is not None
    assert "mcp bind failed" in result.error
    assert out_path.is_file()


@pytest.mark.asyncio
async def test_codex_stateless_startup_timeout_records_wall_budget_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3-01: startup timeout records wall_budget_exhausted and writes turn_0001.json."""
    import threading
    import time

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    release_start = threading.Event()

    class _HangingStartMcpServer(_FakeMcpServer):
        def start(self) -> str:
            release_start.wait(timeout=5.0)
            return "http://127.0.0.1:0/mcp/"

        def stop(self) -> bool:
            release_start.set()
            self.stopped = True
            return True

    monkeypatch.setattr(codex_driver, "HttpMcpServer", _HangingStartMcpServer)

    out_path = tmp_path / "codex_startup_timeout.log"
    try:
        result = await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path,
            output_path=out_path,
            dashboard_events=NullDashboardEventSink(),
            cwd=str(tmp_path),
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            retry_budget=RetryBudget(
                turn_timeout_s=5.0,
                wall_timeout_s=0.08,
                started=time.monotonic(),
                backoffs_s=(0.0,),
                jitter=False,
            ),
        )
    finally:
        release_start.set()

    assert result.stop_reason == "wall_budget_exhausted"
    assert result.error is None
    assert out_path.is_file()
    turn_file = tmp_path / "stateless" / "turn_0001.json"
    assert turn_file.is_file()
    turn_data = json.loads(turn_file.read_text(encoding="utf-8"))
    assert turn_data["stop_reason"] == "wall_budget_exhausted"
    assert "startup" in str(turn_data.get("error", ""))


@pytest.mark.asyncio
async def test_codex_stateless_startup_cancellation_does_not_raise_file_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3-01: cancellation during _ensure_runtime returns cancelled without FileNotFoundError."""
    import threading

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    entered_start = threading.Event()
    release_start = threading.Event()

    class _BlockingStartMcpServer(_FakeMcpServer):
        def start(self) -> str:
            entered_start.set()
            release_start.wait(timeout=5.0)
            return "http://127.0.0.1:0/mcp/"

        def stop(self) -> bool:
            release_start.set()
            self.stopped = True
            return True

    monkeypatch.setattr(codex_driver, "HttpMcpServer", _BlockingStartMcpServer)

    out_path = tmp_path / "codex_startup_cancel.log"
    task = asyncio.create_task(
        run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path,
            output_path=out_path,
            dashboard_events=NullDashboardEventSink(),
            cwd=str(tmp_path),
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            retry_budget=_fast_retry_budget(),
        )
    )
    try:
        for _ in range(100):
            if entered_start.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered_start.is_set()
        task.cancel()
        release_start.set()
        result = await task
    finally:
        release_start.set()

    assert result.stop_reason == "cancelled"
    assert out_path.is_file()


@pytest.mark.asyncio
async def test_codex_stateless_accept_near_deadline_converges_via_post_interrupt_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3-02: cell accepted right before deadline gets bounded post-interrupt window and succeeds."""
    monkeypatch.setattr(codex_driver, "_POST_ACCEPT_ITEM_WAIT_S", 5.0)
    monkeypatch.setattr(codex_driver, "_POST_INTERRUPT_TIMEOUT_S", 1.0)
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    interrupted_ev = asyncio.Event()

    class _InterruptAwareTurn(_ScriptedTurn):
        async def interrupt(self) -> None:
            await super().interrupt()
            interrupted_ev.set()

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='near deadline ok')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            # Accept right before the 0.08s deadline expires, without emitting item/completed.
            await asyncio.sleep(0.05)
            _submit_via_mcp(code)
            # Wait until post-accept interrupt is issued (after deadline has passed),
            # then converge cleanly with turn/completed.
            await asyncio.wait_for(interrupted_ev.wait(), timeout=2.0)
            yield _turn_completed_event("interrupted")

        return _InterruptAwareTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(max_retries=1, turn_timeout_s=0.08),
    )

    assert result.stop_reason == "finish"
    assert result.error is None
    assert result.stats["cells_executed"] == 1
    assert result.finish_result is not None
    assert result.finish_result["status"] == "success"


@pytest.mark.parametrize("fail_mode", ["return_false", "raise_error"])
def test_locked_mcp_server_stop_returns_false_when_interrupted_start_cleanup_fails(
    fail_mode: str,
) -> None:
    """R3-09: _LockedMcpServer.stop() returns False when interrupted start()'s inner.stop() fails."""
    import threading

    entered_start = threading.Event()
    release_start = threading.Event()

    class _FailingStopOnInterruptServer:
        def start(self) -> str:
            entered_start.set()
            release_start.wait(timeout=5.0)
            return "http://127.0.0.1:0/mcp/"

        def stop(self) -> bool:
            if fail_mode == "return_false":
                return False
            raise RuntimeError("inner stop exploded")

    locked = _LockedMcpServer(_FailingStopOnInterruptServer())
    start_errors: list[BaseException] = []

    def _bg_start() -> None:
        try:
            locked.start()
        except BaseException as exc:
            start_errors.append(exc)

    t = threading.Thread(target=_bg_start, daemon=True)
    t.start()
    assert entered_start.wait(timeout=2.0)

    def _release_soon() -> None:
        threading.Event().wait(0.03)
        release_start.set()

    releaser = threading.Thread(target=_release_soon, daemon=True)
    releaser.start()

    ok = locked.stop(timeout_s=2.0)
    t.join(timeout=2.0)
    releaser.join(timeout=2.0)

    assert ok is False
    assert len(start_errors) == 1
    # Subsequent stop() calls continue reporting False because stop failed.
    assert locked.stop(timeout_s=0.5) is False


@pytest.mark.asyncio
async def test_codex_stateless_run_cancellable_shields_on_cancel_under_reentrant_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3-10: _run_cancellable shields on_cancel and _cancel_and_reap against re-entrant cancel."""
    import threading

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    collect_started = threading.Event()
    collect_release = threading.Event()
    on_cancel_entered = asyncio.Event()
    on_cancel_completed = False

    def _slow_collect(self: Any) -> Any:
        collect_started.set()
        collect_release.wait(timeout=5.0)
        return SimpleNamespace(images=(), is_error=False, native_finish=None)

    async def _slow_cancel_policy_tools(pt: Any, *, timeout_s: float = 5.0) -> bool:
        nonlocal on_cancel_completed
        del pt, timeout_s
        on_cancel_entered.set()
        await asyncio.sleep(0.05)
        collect_release.set()
        on_cancel_completed = True
        return True

    monkeypatch.setattr(codex_driver.ObservationCollector, "collect", _slow_collect)
    monkeypatch.setattr(codex_driver, "_cancel_policy_tools", _slow_cancel_policy_tools)

    task = asyncio.create_task(
        run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            cwd=str(tmp_path),
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            retry_budget=_fast_retry_budget(),
        )
    )
    try:
        for _ in range(100):
            if collect_started.is_set():
                break
            await asyncio.sleep(0.01)
        assert collect_started.is_set()
        task.cancel()
        await asyncio.wait_for(on_cancel_entered.wait(), timeout=2.0)
        # Issue a re-entrant cancel while _run_cancellable's on_cancel is running.
        task.cancel()
        result = await task
    finally:
        collect_release.set()

    assert result.stop_reason == "cancelled"
    assert on_cancel_completed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_max_turns", [0, -1, -10])
async def test_codex_stateless_rejects_non_positive_max_turns(
    tmp_path: Path, bad_max_turns: int
) -> None:
    """R3-11: run_stateless_codex rejects max_turns < 1 with ValueError."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    with pytest.raises(ValueError, match="max_turns must be positive"):
        await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=bad_max_turns,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            cwd=str(tmp_path),
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
        )


@pytest.mark.asyncio
async def test_codex_stateless_turn_artifact_records_saved_images(
    tmp_path: Path,
) -> None:
    """PAR-06: turn_NNNN.json records saved image paths when images are enabled and [] otherwise."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=True)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='images tracked')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    out_with_imgs = tmp_path / "with_imgs"
    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=out_with_imgs,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=False,
        retry_budget=_fast_retry_budget(),
    )
    assert result.stop_reason == "finish"
    turn_data = json.loads(
        (out_with_imgs / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert isinstance(turn_data["images"], list)
    assert len(turn_data["images"]) == 1
    assert Path(turn_data["images"][0]).is_file()

    # With no_images=True, turn_0001.json records images == [].
    policy_tools_no_img, _ = _make_stateless_toolkit(tmp_path, include_image=True)
    out_no_imgs = tmp_path / "no_imgs"
    result_no_img = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools_no_img,
        max_turns=2,
        output_dir=out_no_imgs,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )
    assert result_no_img.stop_reason == "finish"
    turn_data_no_img = json.loads(
        (out_no_imgs / "stateless" / "turn_0001.json").read_text(encoding="utf-8")
    )
    assert turn_data_no_img["images"] == []


def test_disabled_host_skills_override_scans_ancestor_agents_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3-14: _disabled_host_skills_override scans ancestor .agents/skills directories."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty_codex_home"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "empty_home"))

    ancestor_skill = tmp_path / ".agents" / "skills" / "anc_skill" / "SKILL.md"
    ancestor_skill.parent.mkdir(parents=True)
    ancestor_skill.write_text("# ancestor skill\n", encoding="utf-8")

    nested_cwd = tmp_path / "workspace" / "subproject"
    nested_cwd.mkdir(parents=True)

    override = codex_driver._disabled_host_skills_override(str(nested_cwd))
    assert override is not None
    assert str(ancestor_skill.resolve()) in override


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_val", [0, -1.5, float("nan"), float("inf"), float("-inf")]
)
async def test_codex_stateless_validates_explicit_timeout_s_and_turn_timeout_s(
    tmp_path: Path, bad_val: float
) -> None:
    """PAR-05: explicit timeout_s and turn_timeout_s must be finite and > 0."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    with pytest.raises(ValueError, match="timeout_s"):
        await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            cwd=str(tmp_path),
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            timeout_s=bad_val,
        )

    with pytest.raises(ValueError, match="turn_timeout_s"):
        await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            cwd=str(tmp_path),
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            turn_timeout_s=bad_val,
        )


@pytest.mark.asyncio
async def test_execute_ephemeral_turn_timeout_includes_retry_diagnostics(
    tmp_path: Path,
) -> None:
    """PAR-05: _execute_ephemeral_turn TimeoutError includes retries and last_retry diagnostics."""

    class _RetryingTimeoutStream:
        def __init__(self) -> None:
            self._emitted = False

        def __aiter__(self) -> _RetryingTimeoutStream:
            return self

        async def __anext__(self) -> dict[str, Any]:
            if not self._emitted:
                self._emitted = True
                return {
                    "method": "error",
                    "payload": {
                        "will_retry": True,
                        "error": {"message": "upstream overloaded"},
                    },
                }
            await asyncio.sleep(5.0)
            raise StopAsyncIteration

        async def aclose(self) -> None:
            return None

    class _TurnHandle:
        id = "trn_diag"

        def stream(self) -> _RetryingTimeoutStream:
            return _RetryingTimeoutStream()

        async def interrupt(self) -> None:
            return None

    class _Thread:
        id = "thr_diag"

        async def turn(self, inputs: Any, **opts: Any) -> _TurnHandle:
            del inputs, opts
            return _TurnHandle()

    class _Codex:
        async def thread_start(self, **opts: Any) -> _Thread:
            del opts
            return _Thread()

    gate = _TurnSubmissionGate()
    recorder = codex_driver._StatelessRecorder(
        dashboard_events=NullDashboardEventSink()
    )
    out_path = tmp_path / "out.txt"
    raw_path = tmp_path / "raw.jsonl"
    with out_path.open("w") as out_f, raw_path.open("w") as raw_f:
        with pytest.raises(asyncio.TimeoutError) as exc_info:
            await codex_driver._execute_ephemeral_turn(
                codex=_Codex(),
                turn=1,
                next_cell_index=1,
                gate=gate,
                system_prompt=SYSTEM_PROMPT,
                turn_inputs=[],
                thread_options={},
                turn_options={},
                recorder=recorder,
                attempt_timeout_s=0.08,
                output_file=out_f,
                raw_file=raw_f,
            )

    msg = str(exc_info.value)
    assert "retries=1" in msg
    assert "last_retry=" in msg
    assert "upstream overloaded" in msg


@pytest.mark.asyncio
async def test_codex_stateless_custom_retry_backoffs_govern_capacity_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4-10: custom retry_backoffs_s also sets RetryBudget.capacity_backoffs_s."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    captured_budgets: list[RetryBudget] = []
    orig_retry = codex_driver.run_with_transient_retries

    async def _spy_retry(operation: Any, *, budget: RetryBudget, **kwargs: Any) -> Any:
        captured_budgets.append(budget)
        return await orig_retry(operation, budget=budget, **kwargs)

    monkeypatch.setattr(codex_driver, "run_with_transient_retries", _spy_retry)

    attempt_count = 0

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        nonlocal attempt_count
        del turn_num, inputs, turn_opts
        attempt_count += 1
        if attempt_count == 1:

            async def fail_stream() -> AsyncIterator[dict[str, Any]]:
                yield {
                    "method": "error",
                    "payload": {
                        "will_retry": True,
                        "error": {
                            "message": "Upstream pool is currently at capacity",
                        },
                    },
                }

            return _ScriptedTurn(fail_stream)

        code = "robo.finish(status='success', summary='recovered')"

        async def ok_stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(ok_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)
    custom_backoffs = (0.01, 0.02)
    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_backoffs_s=custom_backoffs,
    )

    assert result.stop_reason == "finish"
    assert attempt_count == 2
    assert captured_budgets
    assert captured_budgets[0].backoffs_s == custom_backoffs
    assert captured_budgets[0].capacity_backoffs_s == custom_backoffs
    assert result.stats["capacity_fast_retries"] == 1


@pytest.mark.asyncio
async def test_codex_stateless_startup_timeout_without_wall_budget_preserves_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4-11: startup TimeoutError with timeout_s=None sets stop_reason='planner_error' and keeps result.error."""
    import threading

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    release_start = threading.Event()

    class _HangingStartMcpServer:
        def __init__(self, toolkit: Any) -> None:
            self.toolkit = toolkit
            self.stopped = False

        def start(self) -> str:
            release_start.wait(timeout=5.0)
            return "http://127.0.0.1:0/mcp/"

        def stop(self) -> bool:
            release_start.set()
            self.stopped = True
            return True

    monkeypatch.setattr(codex_driver, "HttpMcpServer", _HangingStartMcpServer)

    try:
        result = await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            cwd=str(tmp_path),
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            timeout_s=None,
            turn_timeout_s=0.08,
        )
    finally:
        release_start.set()

    assert result.stop_reason == "planner_error"
    assert result.error
    assert "startup" in result.error


@pytest.mark.asyncio
async def test_codex_stateless_config_build_failure_stops_started_mcp_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-4: if build_stateless_codex_config raises after start(), the started MCP server is stopped cleanly."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    server_events: list[str] = []

    class _TrackingMcpServer:
        def __init__(self, toolkit: Any) -> None:
            self.toolkit = toolkit

        def start(self) -> str:
            server_events.append("start")
            return "http://127.0.0.1:0/mcp/"

        def stop(self) -> bool:
            server_events.append("stop")
            return True

    def _boom_config(**kwargs: Any) -> Any:
        del kwargs
        raise RuntimeError("config boom")

    monkeypatch.setattr(codex_driver, "HttpMcpServer", _TrackingMcpServer)
    monkeypatch.setattr(codex_driver, "build_stateless_codex_config", _boom_config)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
    )

    assert server_events == ["start", "stop"]
    assert result.stop_reason == "planner_error"
    assert result.error is not None and "config boom" in result.error
    assert result.stop_info is not None
    assert result.stop_info["cleanup_complete"] is True


@pytest.mark.asyncio
async def test_codex_stateless_turn2_ensure_runtime_transient_error_retries_after_turn1_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-01: gate.reset() clears Turn 1's accepted_code so Turn 2 retries a transient _ensure_runtime error."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    codex_init_calls = 0

    class _FlakyTurn2Codex(_ScriptedCodex):
        def __init__(self, config: Any) -> None:
            nonlocal codex_init_calls
            codex_init_calls += 1
            if codex_init_calls == 2:
                raise TransportClosedError("transient startup failure on turn 2")
            super().__init__(config)

    monkeypatch.setattr(codex_driver.openai_codex, "AsyncCodex", _FlakyTurn2Codex)
    orig_exec_turn = codex_driver._execute_ephemeral_turn

    async def _exec_turn_requesting_reset_after_turn1(**kwargs: Any) -> Any:
        outcome = await orig_exec_turn(**kwargs)
        if kwargs.get("turn") == 1:
            outcome.needs_reset = True
        return outcome

    monkeypatch.setattr(
        codex_driver, "_execute_ephemeral_turn", _exec_turn_requesting_reset_after_turn1
    )

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        if turn_num == 1:
            code = "robo.move_arm()"

            async def turn1_stream() -> AsyncIterator[dict[str, Any]]:
                _submit_via_mcp(code)
                yield _mcp_python_completed_event(code)
                yield _turn_completed_event("interrupted")

            return _ScriptedTurn(turn1_stream)

        code = "robo.finish(status='success', summary='turn 2 recovered')"

        async def turn2_stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(turn2_stream)

    _FlakyTurn2Codex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
    )

    assert result.stop_reason == "finish"
    assert result.stats["turns_used"] == 2
    assert result.stats["retries_used"] == 1
    assert codex_init_calls == 3


@pytest.mark.asyncio
async def test_codex_stateless_turn2_cancelled_during_collect_has_empty_submission_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-01: cancelling Turn 2 during collector.collect() writes empty submission_attempts, not Turn 1's."""
    import threading

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    release_collect = threading.Event()
    collect_calls = 0
    orig_collect = codex_driver.ObservationCollector.collect

    def _cancel_on_turn2_collect(self: Any) -> Any:
        nonlocal collect_calls
        collect_calls += 1
        if collect_calls == 2:
            loop.call_soon_threadsafe(stop_event.set)
            release_collect.wait(timeout=5.0)
        return orig_collect(self)

    monkeypatch.setattr(
        codex_driver.ObservationCollector, "collect", _cancel_on_turn2_collect
    )

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.move_arm()"

        async def turn1_stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(turn1_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    try:
        result = await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=3,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            cwd=str(tmp_path),
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            dashboard_interaction=SimpleNamespace(stop_event=stop_event),
        )
    finally:
        release_collect.set()

    assert result.stop_reason == "cancelled"
    turn1_payload = json.loads((tmp_path / "stateless" / "turn_0001.json").read_text())
    turn2_payload = json.loads((tmp_path / "stateless" / "turn_0002.json").read_text())
    assert len(turn1_payload["submission_attempts"]) == 1
    assert turn2_payload["stop_reason"] == "cancelled"
    assert turn2_payload["submission_attempts"] == []


@pytest.mark.asyncio
async def test_codex_stateless_startup_timeout_with_large_wall_budget_is_planner_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-09: startup TimeoutError with remaining wall budget is classified as planner_error, not wall_budget_exhausted."""
    import threading

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    release_start = threading.Event()

    class _HangingStartMcpServer:
        def __init__(self, toolkit: Any) -> None:
            self.toolkit = toolkit

        def start(self) -> str:
            release_start.wait(timeout=5.0)
            return "http://127.0.0.1:0/mcp/"

        def stop(self) -> bool:
            release_start.set()
            return True

    monkeypatch.setattr(codex_driver, "HttpMcpServer", _HangingStartMcpServer)

    try:
        result = await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            cwd=str(tmp_path),
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            timeout_s=60.0,
            turn_timeout_s=0.05,
        )
    finally:
        release_start.set()

    assert result.stop_reason == "planner_error"
    assert result.error is not None
    assert "timed out" in result.error


@pytest.mark.asyncio
async def test_attach_interaction_stop_event_watches_threading_direct_event() -> None:
    """R5-10: _attach_interaction_stop_event watches a threading.Event stop_event without waiting for wait_for_interaction_change."""
    import threading

    release_wait = threading.Event()

    class _BlockingInteraction:
        def __init__(self) -> None:
            self.stop_event = threading.Event()
            self.interaction_version = 0

        def wait_for_interaction_change(self, version: int) -> int:
            release_wait.wait(timeout=5.0)
            return version

    interaction = _BlockingInteraction()
    merged, tasks = codex_driver._attach_interaction_stop_event(interaction, None)
    try:
        assert not merged.is_set()
        interaction.stop_event.set()
        await asyncio.wait_for(merged.wait(), timeout=1.0)
        assert merged.is_set()
    finally:
        release_wait.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_codex_stateless_dashboard_state_activity_and_interrupt(
    tmp_path: Path,
) -> None:
    """R6-01: run_stateless_codex sets planner_activity='busy' so DashboardState.request_interrupt() works and seals on exit."""
    from rpent.dashboard.state import DashboardState

    dashboard = DashboardState(
        output_dir=tmp_path,
        dashboard_spec={
            "task": {
                "command": "/task",
                "usage": "/task",
                "fields": (),
                "display": "task",
                "output_slug": "task",
            },
            "runtime_components": (),
            "primitives": (),
        },
    )
    assert dashboard.planner_activity == "starting"
    assert dashboard.request_interrupt() == "noop"

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    turn_entered = asyncio.Event()

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def stream() -> AsyncIterator[dict[str, Any]]:
            turn_entered.set()
            await asyncio.Event().wait()
            yield _turn_completed_event("completed")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    run_task = asyncio.create_task(
        run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path,
            dashboard_events=dashboard,
            dashboard_interaction=dashboard,
            cwd=str(tmp_path),
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            retry_budget=_fast_retry_budget(),
        )
    )
    try:
        await asyncio.wait_for(turn_entered.wait(), timeout=5.0)
        assert dashboard.planner_activity == "busy"
        assert dashboard.request_interrupt() == "accepted"
        result = await asyncio.wait_for(run_task, timeout=5.0)
    finally:
        if not run_task.done():
            run_task.cancel()
            await asyncio.gather(run_task, return_exceptions=True)

    assert result.stop_reason == "cancelled"
    assert dashboard.planner_activity == "ended"


@pytest.mark.asyncio
async def test_codex_stateless_internal_timeout_without_wall_budget_does_not_assert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R7-02: internal TimeoutError during observation or cell execution propagates as planner_error, not AssertionError or wall_budget_exhausted."""
    from rpent.planner.stateless.observation import ObservationCollector

    # Case 1: wall_timeout_s=None (default) and observation raises TimeoutError.
    policy_tools_1, _ = _make_stateless_toolkit(
        tmp_path / "no_wall", include_image=False
    )

    def _obs_timeout(self: Any) -> Any:
        del self
        raise TimeoutError("sensor RPC timeout")

    with monkeypatch.context() as mp:
        mp.setattr(ObservationCollector, "collect", _obs_timeout)
        res_no_wall = await run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools_1,
            max_turns=2,
            output_dir=tmp_path / "no_wall",
            dashboard_events=NullDashboardEventSink(),
            cwd=str(tmp_path / "no_wall"),
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            retry_budget=_fast_retry_budget(),
        )

    assert res_no_wall.stop_reason == "planner_error"
    assert "TimeoutError" in (res_no_wall.error or "")
    assert "AssertionError" not in (res_no_wall.error or "")

    # Case 2: ample wall_timeout_s and cell execution raises internal TimeoutError.
    policy_tools_2, _ = _make_stateless_toolkit(
        tmp_path / "with_wall", include_image=False
    )

    def _cell_timeout(name: str, input_dict: dict[str, Any]) -> ToolResult:
        del name, input_dict
        raise TimeoutError("controller RPC timeout")

    monkeypatch.setattr(policy_tools_2, "execute_tool", _cell_timeout)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.move_arm()"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    import time

    res_with_wall = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools_2,
        max_turns=2,
        output_dir=tmp_path / "with_wall",
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path / "with_wall"),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=RetryBudget(
            turn_timeout_s=5.0,
            wall_timeout_s=60.0,
            started=time.monotonic(),
            backoffs_s=(0.0,),
            jitter=False,
        ),
    )

    assert res_with_wall.stop_reason == "planner_error"
    assert "TimeoutError" in (res_with_wall.error or "")


@pytest.mark.asyncio
async def test_codex_stateless_input_queue_interrupt_command_cancels_run(
    tmp_path: Path,
) -> None:
    """R7-03: /interrupt sent via input_queue cancels an in-flight stateless Codex run."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    stream_started = asyncio.Event()

    def handle_hang(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def stream() -> AsyncIterator[dict[str, Any]]:
            stream_started.set()
            await asyncio.Event().wait()
            yield _turn_completed_event("completed")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_hang)

    iq: queue.Queue[str | None] = queue.Queue()

    async def _send_interrupt() -> None:
        await asyncio.wait_for(stream_started.wait(), timeout=2.0)
        iq.put("/interrupt")

    trigger = asyncio.create_task(_send_interrupt())
    try:
        result = await asyncio.wait_for(
            run_stateless_codex(
                system_prompt=SYSTEM_PROMPT,
                user_message=TASK_PROMPT,
                toolkit=policy_tools,
                max_turns=2,
                output_dir=tmp_path,
                dashboard_events=NullDashboardEventSink(),
                cwd=str(tmp_path),
                thread_options={"model": "fake-codex"},
                turn_options={"model": "fake-codex"},
                no_images=True,
                input_queue=iq,
                retry_budget=_fast_retry_budget(),
            ),
            timeout=5.0,
        )
    finally:
        await trigger

    assert result.stop_reason == "cancelled"


@pytest.mark.asyncio
async def test_codex_stateless_usage_event_reports_primitive_call_count(
    tmp_path: Path,
) -> None:
    """R8-03: UsageEvent.tool_calls reflects executed robo.* primitive count, matching stats['tool_calls']."""
    from rpent.dashboard.events import UsageEvent

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    fake_session = policy_tools._session
    assert fake_session is not None
    orig_execute = fake_session.execute

    def _multi_move_execute(code: str, *, timeout_s: float) -> dict[str, Any]:
        count = code.count("robo.move_arm()")
        if count > 1:
            for _ in range(count - 1):
                policy_tools._dispatch("move_arm", {})
        return orig_execute(code, timeout_s=timeout_s)

    fake_session.execute = _multi_move_execute  # type: ignore[method-assign]
    usage_events: list[UsageEvent] = []

    class _RecordingSink(NullDashboardEventSink):
        def emit(self, event: Any) -> None:
            if isinstance(event, UsageEvent):
                usage_events.append(event)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del inputs, turn_opts
        if turn_num == 1:
            code = "robo.move_arm()\nrobo.move_arm()\nrobo.move_arm()"
        else:
            code = "robo.finish(status='success', summary='done')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _token_usage_event(inp=40 * turn_num, out=10 * turn_num)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=3,
        output_dir=tmp_path,
        dashboard_events=_RecordingSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "finish"
    assert result.stats["tool_calls"] == 4
    assert len(usage_events) >= 2
    assert usage_events[0].tool_calls == 0
    assert usage_events[1].tool_calls == 3


@pytest.mark.asyncio
async def test_codex_stateless_failed_mcp_item_completed_blocks_cell_execution(
    tmp_path: Path,
) -> None:
    """PAR-01: a failed rpent/python item/completed must abort and never execute the accepted cell."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.move_arm()"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield {
                "method": "item/completed",
                "payload": {
                    "item": {
                        "type": "mcpToolCall",
                        "server": "rpent",
                        "tool": "python",
                        "status": "failed",
                        "error": "MCP transport error",
                        "arguments": {"code": code},
                    }
                },
            }
            yield _turn_completed_event("completed")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "planner_error"
    assert result.stats["cells_executed"] == 0
    assert "failed" in (result.error or "").lower()


@pytest.mark.asyncio
async def test_codex_stateless_unconfirmed_accept_at_turn_completed_blocks_execution(
    tmp_path: Path,
) -> None:
    """PAR-01: turn/completed without a confirmed item/completed must not execute accepted code."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.move_arm()"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _turn_completed_event("completed")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )

    assert result.stop_reason == "planner_error"
    assert result.stats["cells_executed"] == 0
    assert "lacked confirmed terminal state" in (result.error or "")


@pytest.mark.asyncio
async def test_codex_stateless_reset_runtime_stops_server_and_avoids_double_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R8-09: failed _close_codex() still stops MCP server and is not retried a second time in finally."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    close_calls = 0
    stop_calls = 0

    def handle_transient(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def fail_stream() -> AsyncIterator[dict[str, Any]]:
            raise TransportClosedError("transient disconnect")
            yield {}  # pragma: no cover

        return _ScriptedTurn(fail_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_transient)

    async def _fail_close(codex: Any, *, timeout_s: float = 5.0) -> bool:
        nonlocal close_calls
        del codex, timeout_s
        close_calls += 1
        return False

    orig_stop = codex_driver._stop_mcp_server

    async def _count_stop(server: Any, *, timeout_s: float = 5.0) -> bool:
        nonlocal stop_calls
        stop_calls += 1
        return await orig_stop(server, timeout_s=timeout_s)

    monkeypatch.setattr(codex_driver, "_close_codex", _fail_close)
    monkeypatch.setattr(codex_driver, "_stop_mcp_server", _count_stop)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(max_retries=2),
    )

    assert result.stop_reason == "planner_error"
    assert close_calls == 1
    assert stop_calls == 1


def test_codex_stateless_reasoning_empty_summary_falls_back_to_content() -> None:
    """PAR-10: truthy summary with empty text falls back to content in _StatelessRecorder."""
    from rpent.dashboard.events import TranscriptEvent

    events: list[Any] = []

    class _RecordingSink(NullDashboardEventSink):
        def emit(self, event: Any) -> None:
            events.append(event)

    recorder = codex_driver._StatelessRecorder(dashboard_events=_RecordingSink())
    rendered = recorder._render_item(
        {
            "type": "reasoning",
            "id": "r1",
            "summary": [{"text": ""}],
            "content": [{"text": "fallback reasoning content"}],
        }
    )

    assert "fallback reasoning content" in rendered
    thinking_events = [e for e in events if isinstance(e, TranscriptEvent)]
    assert len(thinking_events) == 1
    assert thinking_events[0].payload["text"] == "fallback reasoning content"


@pytest.mark.asyncio
async def test_codex_stateless_wall_timeout_handles_clock_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R8-08: expired wall asyncio.timeout classifies as wall_budget_exhausted even if remaining_wall_s() > 0."""
    import time

    from rpent.planner.stateless.observation import ObservationCollector

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def _slow_collect(self: ObservationCollector) -> Any:
        del self
        time.sleep(0.4)
        raise AssertionError("should have timed out")

    monkeypatch.setattr(ObservationCollector, "collect", _slow_collect)
    monkeypatch.setattr(RetryBudget, "remaining_wall_s", lambda self: 0.05)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=RetryBudget(
            turn_timeout_s=5.0,
            wall_timeout_s=10.0,
            started=time.monotonic(),
            backoffs_s=(0.0,),
            jitter=False,
        ),
    )

    assert result.stop_reason == "wall_budget_exhausted"


def test_codex_stateless_validates_context_window(tmp_path: Path) -> None:
    """R9-09: CodexPlanner and run_stateless_codex reject non-positive or bool context_window."""
    for bad in (0, -100, True, False):
        with pytest.raises(ValueError, match="context_window"):
            CodexPlanner(
                output_dir=str(tmp_path),
                repo_root=tmp_path,
                dashboard_events=NullDashboardEventSink(),
                model="fake-codex",
                stateless=True,
                context_window=bad,  # type: ignore[arg-type]
            )

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    for bad in (0, -1, True):
        with pytest.raises(ValueError, match="context_window"):
            asyncio.run(
                run_stateless_codex(
                    system_prompt=SYSTEM_PROMPT,
                    user_message=TASK_PROMPT,
                    toolkit=policy_tools,
                    max_turns=2,
                    output_dir=tmp_path,
                    dashboard_events=NullDashboardEventSink(),
                    cwd=str(tmp_path),
                    thread_options={"model": "fake-codex"},
                    turn_options={"model": "fake-codex"},
                    context_window=bad,  # type: ignore[arg-type]
                )
            )


def test_codex_error_classifies_asyncio_timeout_error() -> None:
    """R9-02: classify_codex_error classifies asyncio.TimeoutError as transient."""
    from rpent.planner.stateless.codex_errors import classify_codex_error

    assert classify_codex_error(asyncio.TimeoutError("rpc timed out")) == (
        "transient",
        False,
    )


def test_codex_error_non_retryable_token_checks_fallbacks() -> None:
    """R10-10: classify_codex_error checks _CODEX_NON_RETRYABLE_TOKENS against fallback str(item)."""
    from rpent.planner.stateless.codex_errors import classify_codex_error

    class _CustomErrorObj:
        def __str__(self) -> str:
            return "Upstream rejected: incorrect api key provided"

    assert classify_codex_error(_CustomErrorObj()) == ("non_retryable", False)


@pytest.mark.asyncio
async def test_codex_stateless_failed_mcp_item_completed_switches_to_post_int_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R10-08: failed matching rpent python item/completed clears accept_confirm_deadline and bounds wait via post_int_deadline."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    monkeypatch.setattr(codex_driver, "_POST_ACCEPT_ITEM_WAIT_S", 5.0)
    monkeypatch.setattr(codex_driver, "_POST_INTERRUPT_TIMEOUT_S", 0.05)

    def handle_failed_item_then_hang(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def _stream() -> AsyncIterator[dict[str, Any]]:
            # Accept a cell via the live MCP server, then emit a failed item/completed and hang.
            _submit_via_mcp("robo.read_pose()")
            yield {
                "method": "item/completed",
                "payload": {
                    "item": {
                        "type": "mcpToolCall",
                        "server": "rpent",
                        "tool": "mcp__rpent__python",
                        "arguments": {"code": "robo.read_pose()"},
                        "status": "failed",
                        "error": "mcp failed",
                    }
                },
            }
            await asyncio.sleep(10.0)

        return _ScriptedTurn(_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_failed_item_then_hang)

    import time as time_mod

    started = time_mod.monotonic()
    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(max_retries=0),
    )
    elapsed = time_mod.monotonic() - started

    assert result.stop_reason == "planner_error"
    assert result.error is not None
    assert "post-accept interrupt timed out" in result.error
    assert elapsed < 1.0


def test_locked_mcp_server_stop_restores_started_on_exception() -> None:
    """If inner.stop() raises, _LockedMcpServer keeps _started=True so retry stop() actually runs."""
    stop_calls = 0

    class _FlakyInnerServer:
        def start(self) -> str:
            return "http://127.0.0.1:0/mcp"

        def stop(self) -> bool:
            nonlocal stop_calls
            stop_calls += 1
            if stop_calls == 1:
                raise RuntimeError("transient stop failure")
            return True

    locked = codex_driver._LockedMcpServer(_FlakyInnerServer())
    assert locked.start() == "http://127.0.0.1:0/mcp"

    with pytest.raises(RuntimeError, match="transient stop failure"):
        locked.stop()

    assert locked.stop() is True
    assert stop_calls == 2


@pytest.mark.asyncio
async def test_codex_stateless_writes_utf8_artifacts_explicitly(
    tmp_path: Path,
) -> None:
    """output_path, raw_stream_path, and .last must be written as UTF-8 for non-ASCII text."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    non_ascii_text = "完成抓取任务 — 机器人已就位 ✓"

    def handle_utf8_text(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts

        async def _stream() -> AsyncIterator[dict[str, Any]]:
            yield {
                "method": "item/completed",
                "payload": {
                    "item": {
                        "type": "agentMessage",
                        "text": non_ascii_text,
                    }
                },
            }
            yield _turn_completed_event("completed")

        return _ScriptedTurn(_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_utf8_text)

    out_path = tmp_path / "codex_output.txt"
    await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=1,
        output_dir=tmp_path,
        output_path=out_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(max_retries=0),
    )

    last_candidates = list(tmp_path.glob("codex_output*.last"))
    assert last_candidates
    assert non_ascii_text in last_candidates[0].read_text(encoding="utf-8")
    assert non_ascii_text in out_path.read_text(encoding="utf-8")
    raw_candidates = list(tmp_path.glob("codex_output*.jsonl"))
    assert raw_candidates
    assert non_ascii_text in raw_candidates[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_codex_stateless_teardown_cancel_policy_tools_failure_sets_execution_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R12-02: teardown _cancel_policy_tools returning False or raising sets execution_certain=False."""

    def handle_finish(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='done')"

        async def _stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_finish)

    # Case 1: cancel_active_and_wait returns False
    policy_false, _ = _make_stateless_toolkit(tmp_path / "false", include_image=False)
    monkeypatch.setattr(policy_false, "cancel_active_and_wait", lambda: False)
    res_false = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_false,
        max_turns=2,
        output_dir=tmp_path / "false",
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
    )
    assert res_false.stop_info is not None
    assert res_false.stop_info["cleanup_complete"] is False
    assert res_false.stop_info["execution_certain"] is False

    # Case 2: cancel_active_and_wait raises
    policy_exc, _ = _make_stateless_toolkit(tmp_path / "exc", include_image=False)

    def _boom() -> bool:
        raise RuntimeError("drain boom")

    monkeypatch.setattr(policy_exc, "cancel_active_and_wait", _boom)
    res_exc = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_exc,
        max_turns=2,
        output_dir=tmp_path / "exc",
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
    )
    assert res_exc.stop_info is not None
    assert res_exc.stop_info["cleanup_complete"] is False
    assert res_exc.stop_info["execution_certain"] is False


@pytest.mark.asyncio
async def test_codex_stateless_pre_turn_cancel_sets_process_interrupted(
    tmp_path: Path,
) -> None:
    """R12-06: pre-turn cancellation sets process_interrupted=True and result_delivery_complete=False."""
    from rpent.planner.base import PlannerCancellation

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    cancellation = PlannerCancellation()
    cancellation.cancel()

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cancellation=cancellation,
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
    )

    assert result.stop_reason == "cancelled"
    assert result.stop_info is not None
    assert result.stop_info["process_interrupted"] is True
    assert result.stop_info["result_delivery_complete"] is False


def test_reject_host_mcp_servers_handles_non_utf8_config_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R12-07: non-UTF-8 config.toml raises RuntimeError with path and CODEX_HOME hint."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "isolated_home"))
    bad_cfg = tmp_path / ".codex" / "config.toml"
    bad_cfg.parent.mkdir(parents=True, exist_ok=True)
    bad_cfg.write_bytes(b"\xff\xfe\x00\x01")

    with pytest.raises(RuntimeError, match="CODEX_HOME") as exc_info:
        codex_driver._reject_host_mcp_servers(str(tmp_path))
    assert str(bad_cfg) in str(exc_info.value)


def test_codex_stateless_no_code_extra_instruction_uses_codex_mcp_tool_name() -> None:
    """R13-08: _NO_CODE_EXTRA_INSTRUCTION references tools.mcp__rpent__python to match system prompt."""
    assert "`tools.mcp__rpent__python`" in codex_driver._NO_CODE_EXTRA_INSTRUCTION
    assert "`python`" not in codex_driver._NO_CODE_EXTRA_INSTRUCTION


@pytest.mark.asyncio
async def test_codex_stateless_default_retry_budget_uses_entry_started_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R13-14: default RetryBudget constructed in run_stateless_codex receives started=started_at."""
    captured_started: list[float] = []
    orig_retry_budget = codex_driver.RetryBudget

    def _spy_budget(*args: Any, **kwargs: Any) -> Any:
        captured_started.append(kwargs.get("started"))
        return orig_retry_budget(*args, **kwargs)

    monkeypatch.setattr(codex_driver, "RetryBudget", _spy_budget)
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)

    def handle_finish(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='done')"

        async def _stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _ScriptedTurn(_stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_finish)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        timeout_s=30.0,
    )
    assert result.stop_reason == "finish"
    assert len(captured_started) == 1
    assert isinstance(captured_started[0], float)


@pytest.mark.asyncio
async def test_codex_stateless_wall_timeout_race_with_external_stop_prefers_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R13-03: if AsyncTimeout expires while external cancellation is set (Py3.10 race), classify as cancelled."""
    from rpent.planner.base import PlannerCancellation
    from rpent.planner.stateless.observation import ObservationCollector

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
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

    def _trigger_both(self: Any) -> Any:
        del self
        cancellation.cancel()
        raise asyncio.TimeoutError

    monkeypatch.setattr(codex_driver, "AsyncTimeout", _RacyAsyncTimeout)
    monkeypatch.setattr(ObservationCollector, "collect", _trigger_both)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        cancellation=cancellation,
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        timeout_s=30.0,
    )
    assert result.stop_reason == "cancelled"


def test_stateless_recorder_consumes_default_reasoning_delta_without_duplicate() -> (
    None
):
    """R14-10: reasoning deltas buffered under _default are popped when item/completed lacks id."""
    events: list[dict[str, Any]] = []

    class _Sink(NullDashboardEventSink):
        def emit(self, event: Any) -> None:
            payload = getattr(event, "payload", None)
            if isinstance(payload, dict):
                events.append(payload)

    recorder = codex_driver._StatelessRecorder(_Sink())
    recorder.observe(
        {
            "method": "item/reasoning/textDelta",
            "payload": {"delta": "thinking step"},
        }
    )
    rendered = recorder.observe(
        {
            "method": "item/completed",
            "payload": {"item": {"type": "reasoning", "summary": ["final thought"]}},
        }
    )
    assert "final thought" in rendered
    assert recorder.flush_reasoning() == ""
    thinking_events = [e for e in events if e.get("type") == "thinking"]
    assert len(thinking_events) == 1
    assert thinking_events[0]["text"] == "final thought"


@pytest.mark.asyncio
async def test_codex_stateless_dashboard_watcher_reaped_cleanly_on_exit(
    tmp_path: Path,
) -> None:
    """R14-09: dashboard watcher sleeping in wait_for_interaction_change(0.25s) exits cleanly on cleanup."""
    import threading
    import time

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    wait_entered = threading.Event()
    wait_finished = False

    class _SlowWaitInteraction:
        interaction_version = 0
        planner_activity = "running"

        def wait_for_interaction_change(
            self, version: int, timeout: float | None = None
        ) -> int:
            nonlocal wait_finished
            wait_entered.set()
            time.sleep(min(timeout or 0.25, 0.25))
            wait_finished = True
            return version

        def seal_interaction(self) -> None:
            self.planner_activity = "ended"

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='done')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            for _ in range(50):
                if wait_entered.is_set():
                    break
                await asyncio.sleep(0.01)
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("completed")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        dashboard_interaction=_SlowWaitInteraction(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=_fast_retry_budget(),
    )
    assert result.stop_reason == "finish"
    assert wait_entered.is_set()
    assert wait_finished is True


def test_codex_stateless_report_includes_codex_trace_and_finalizes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R14-08: CodexPlanner(stateless=True) finalizes trace before report.json and does not double-finalize."""
    from rpent.planner import codex as codex_mod

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    trace_dir = tmp_path / "traj"
    trace_dir.mkdir()

    class _FakeState:
        trajectory_dir = trace_dir

        def get_task(self) -> dict[str, str]:
            return {"task": "demo"}

    policy_tools._state = _FakeState()  # type: ignore[attr-defined]
    monkeypatch.setattr(
        type(policy_tools),
        "state",
        property(lambda self: self._state),
    )

    finalize_calls: list[Path] = []

    def _fake_finalize(state: Any, trace_root: Path) -> dict[str, Any]:
        del state
        finalize_calls.append(trace_root)
        return {"rollouts": 1, "trace_dir": str(trace_root)}

    monkeypatch.setattr(codex_mod, "finalize_codex_capture", _fake_finalize)
    monkeypatch.setattr(codex_driver, "finalize_codex_capture", _fake_finalize)

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='traced')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("completed")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    planner = codex_mod.CodexPlanner(
        model="fake-codex",
        output_dir=str(tmp_path),
        dashboard_events=NullDashboardEventSink(),
        repo_root=tmp_path,
        stateless=True,
        no_images=True,
    )
    result = planner.solve(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
    )
    assert result.stop_reason == "finish"
    assert len(finalize_calls) == 1
    assert "codex_trace" in result.stats
    report = json.loads(
        (tmp_path / "stateless" / "report.json").read_text(encoding="utf-8")
    )
    assert report["stats"]["codex_trace"] == result.stats["codex_trace"]


def test_build_stateless_codex_config_skips_model_catalog_when_output_dir_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R15-03: output_dir=None must not write model-catalog.json into cwd."""
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "models_cache.json").write_text(
        json.dumps({"models": [{"slug": "gpt-5-codex"}]}),
        encoding="utf-8",
    )
    cwd_dir = tmp_path / "user_workspace"
    cwd_dir.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    cfg = build_stateless_codex_config(
        mcp_url="http://127.0.0.1:12345/mcp/",
        base_url=None,
        api_key=None,
        cwd=str(cwd_dir),
        model="gpt-5-codex",
        output_dir=None,
    )

    assert not (cwd_dir / "model-catalog.json").exists()
    assert not any(
        item.startswith("model_catalog_json=") for item in (cfg.config_overrides or ())
    )


@pytest.mark.asyncio
async def test_codex_stateless_interrupt_once_resets_flag_on_cancel_during_interrupt(
    tmp_path: Path,
) -> None:
    """R15-08: CancelledError during _safe_interrupt resets interrupt_sent so cleanup retries interrupt."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    interrupt_started = asyncio.Event()
    interrupt_calls = 0

    class _CancelRaceTurn(_ScriptedTurn):
        async def interrupt(self) -> None:
            nonlocal interrupt_calls
            interrupt_calls += 1
            if interrupt_calls == 1:
                interrupt_started.set()
                await asyncio.Event().wait()

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.move_arm()"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            _submit_via_mcp(code)
            yield _token_usage_event(inp=10, out=5)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("interrupted")

        return _CancelRaceTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    run_task = asyncio.create_task(
        run_stateless_codex(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            output_dir=tmp_path,
            dashboard_events=NullDashboardEventSink(),
            cwd=str(tmp_path),
            thread_options={"model": "fake-codex"},
            turn_options={"model": "fake-codex"},
            no_images=True,
            retry_budget=_fast_retry_budget(),
        )
    )
    try:
        await asyncio.wait_for(interrupt_started.wait(), timeout=5.0)
        run_task.cancel()
        result = await asyncio.wait_for(run_task, timeout=5.0)
    finally:
        if not run_task.done():
            run_task.cancel()
            await asyncio.gather(run_task, return_exceptions=True)

    assert result.stop_reason == "cancelled"
    assert interrupt_calls >= 2


@pytest.mark.asyncio
async def test_codex_stateless_asyncio_event_and_dashboard_watchers_exit_promptly(
    tmp_path: Path,
) -> None:
    """R16-02: asyncio.Event watcher exits immediately on stop and seal_interaction wakes dashboard watcher."""
    import threading
    import time as time_mod

    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    wait_entered = threading.Event()
    woken_by_seal = threading.Event()

    class _SealWokenInteraction:
        def __init__(self) -> None:
            self._cond = threading.Condition()
            self.interaction_version = 0
            self.planner_activity = "running"

        def wait_for_interaction_change(
            self, version: int, timeout: float | None = None
        ) -> int:
            with self._cond:
                wait_entered.set()
                self._cond.wait_for(
                    lambda: self.interaction_version != version,
                    timeout=timeout,
                )
                if self.planner_activity == "ended":
                    woken_by_seal.set()
                return self.interaction_version

        def seal_interaction(self) -> None:
            with self._cond:
                self.planner_activity = "ended"
                self.interaction_version += 1
                self._cond.notify_all()

    def handle_turn(
        turn_num: int, inputs: list[Any], turn_opts: dict[str, Any]
    ) -> _ScriptedTurn:
        del turn_num, inputs, turn_opts
        code = "robo.finish(status='success', summary='done')"

        async def stream() -> AsyncIterator[dict[str, Any]]:
            for _ in range(50):
                if wait_entered.is_set():
                    break
                await asyncio.sleep(0.01)
            _submit_via_mcp(code)
            yield _mcp_python_completed_event(code)
            yield _turn_completed_event("completed")

        return _ScriptedTurn(stream)

    _ScriptedCodex.turn_handler = staticmethod(handle_turn)

    existing_stop = asyncio.Event()
    budget = RetryBudget(
        turn_timeout_s=5.0,
        wall_timeout_s=None,
        max_retries=1,
        backoffs_s=(0.0,),
        jitter=False,
        stop_event=existing_stop,
    )
    started = time_mod.monotonic()
    result = await run_stateless_codex(
        system_prompt=SYSTEM_PROMPT,
        user_message=TASK_PROMPT,
        toolkit=policy_tools,
        max_turns=2,
        output_dir=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        dashboard_interaction=_SealWokenInteraction(),
        cwd=str(tmp_path),
        thread_options={"model": "fake-codex"},
        turn_options={"model": "fake-codex"},
        no_images=True,
        retry_budget=budget,
    )
    elapsed_s = time_mod.monotonic() - started
    assert result.stop_reason == "finish"
    assert woken_by_seal.is_set()
    assert elapsed_s < 0.35
