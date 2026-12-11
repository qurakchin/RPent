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
    build_stateless_codex_config,
    run_stateless_codex,
)
from rpent.planner.stateless.history import FULL_FEEDBACK_LAYOUT
from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools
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
        observe_decl = declare_tool(name="observe", readonly=True)(self.observe)
        self.add_tool(observe_decl.with_handler(self.observe))

    def observe(self) -> ToolResult:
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
    ) -> None:
        self._stream_factory = stream_factory
        self._interrupt_error = interrupt_error
        self.interrupt_calls = 0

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
    ) -> None:
        self._handler = handler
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

        def _make_turn(inputs: list[Any], turn_opts: dict[str, Any]) -> _ScriptedTurn:
            type(self).turn_counter += 1
            return type(self).turn_handler(type(self).turn_counter, inputs, turn_opts)

        return _ScriptedThread(_make_turn)

    async def close(self) -> None:
        self.closed = True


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
    monkeypatch.setattr(codex_driver, "_RETRY_BACKOFFS_S", (0.0, 0.0))
    monkeypatch.setattr(codex_driver, "_CAPACITY_RETRY_BACKOFF_S", 0.0)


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
        code_timeout_s=30.0,
        model="gpt-5.4",
        output_dir=tmp_path / "out_proxy",
    )
    overrides_proxy = set(cfg_proxy.config_overrides)

    # All 20 client-side features disabled.
    assert len(CODEX_STATELESS_DISABLED_FEATURES) == 20
    for feature in CODEX_STATELESS_DISABLED_FEATURES:
        assert f"features.{feature}=false" in overrides_proxy

    # MCP python restriction, output_token_limit=30000, and timeout floor (180s).
    assert "mcp_servers.rpent.tool_timeout_sec=180" in overrides_proxy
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
        code_timeout_s=240.0,
        model="gpt-5.4",
        output_dir=out_direct,
    )
    overrides_direct = set(cfg_direct.config_overrides)
    assert "mcp_servers.rpent.tool_timeout_sec=300" in overrides_direct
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

    assert result.stop_reason == "finish"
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

    # Each turn receives [TextInput(prompt), TextInput(img.label), ImageInput(data-url)].
    expected_url = (
        f"data:image/png;base64,{base64.b64encode(PNG_BYTES).decode('ascii')}"
    )
    for turn_inputs in recorded_inputs:
        assert len(turn_inputs) == 3
        assert isinstance(turn_inputs[0], openai_codex.TextInput)
        assert turn_inputs[0].text.startswith(f"FULL_FEEDBACK {FULL_FEEDBACK_LAYOUT}\n")
        assert isinstance(turn_inputs[1], openai_codex.TextInput)
        assert turn_inputs[1].text == "Current camera: cam_wrist"
        assert isinstance(turn_inputs[2], openai_codex.ImageInput)
        assert turn_inputs[2].url == expected_url

    # Turn images persisted under output_dir/input-images/.
    saved_images = sorted((tmp_path / "input-images").glob("*.png"))
    assert len(saved_images) == 2
    assert saved_images[0].name.startswith("turn_0001_00_")
    assert saved_images[1].name.startswith("turn_0002_00_")
    assert all(path.read_bytes() == PNG_BYTES for path in saved_images)

    # Turn 2 prompt includes Turn 1's CellRecord + ACT receipt in JSONL history.
    assert "cell_000001" in recorded_inputs[1][0].text
    assert "robo.observe()" in recorded_inputs[1][0].text
    assert '"primitive": "observe"' in recorded_inputs[1][0].text
    assert '"arm": "ready"' in recorded_inputs[1][0].text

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

    assert result.stop_reason == "finish"
    assert len(recorded_inputs) == 1
    assert len(recorded_inputs[0]) == 1
    assert isinstance(recorded_inputs[0][0], openai_codex.TextInput)
    assert not (tmp_path / "input-images").exists()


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
            policy_tools_ok.execute_tool("python", {"code": code})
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
    )
    assert result_ok.stop_reason == "finish"
    assert result_ok.finish_result is not None
    assert len(_ScriptedCodex.instances) == 3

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
                policy_tools.execute_tool("python", {"code": code})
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
    )

    assert result.stop_reason == "finish"
    assert result.finish_result is not None
    assert len(turns_created) == 2
    # Turn 1 was interrupted immediately on the capacity error event.
    assert turns_created[0].interrupt_calls == 1
    assert len(_ScriptedCodex.instances) == 2
    assert _ScriptedCodex.instances[0].closed is True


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
            policy_tools.execute_tool("python", {"code": code})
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
            policy_tools.execute_tool("python", {"code": code})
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
    assert result.error is not None
    assert "3 consecutive turns" in result.error
    assert result.stats["turns_used"] == 0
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

        code = "robo.observe()"

        async def cell_stream() -> AsyncIterator[dict[str, Any]]:
            policy_tools.execute_tool("python", {"code": code})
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
    assert result.stats["turns_used"] == 2
    assert turn_calls == [1, 2, 3, 4]


@pytest.mark.parametrize(
    "interactive_kwargs",
    [
        {"input_queue": queue.Queue()},
        {"dashboard_interaction": Mock()},
    ],
    ids=["input_queue", "dashboard_interaction"],
)
def test_codex_stateless_rejects_interactive_inputs(
    tmp_path: Path, interactive_kwargs: dict[str, Any]
) -> None:
    """CodexPlanner(stateless=True).solve() raises ValueError on interactive inputs."""
    policy_tools, _ = _make_stateless_toolkit(tmp_path, include_image=False)
    planner = CodexPlanner(
        output_dir=str(tmp_path),
        repo_root=tmp_path,
        dashboard_events=NullDashboardEventSink(),
        model="fake-codex",
        stateless=True,
        no_images=True,
    )
    with pytest.raises(
        ValueError,
        match="--policy-mode stateless does not support interactive",
    ):
        planner.solve(
            system_prompt=SYSTEM_PROMPT,
            user_message=TASK_PROMPT,
            toolkit=policy_tools,
            max_turns=2,
            **interactive_kwargs,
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
    assert result.stop_reason == "timeout"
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
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancel_calls_cancel == 1
