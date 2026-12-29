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

"""Unit tests for ``PydanticAIBackend`` over Pydantic AI ``FunctionModel``."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.messages import ToolCallPart as PydanticToolCallPart
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from rpent.planner.backends.pydantic_ai import PydanticAIBackend
from rpent.planner.context.strategy import Request
from rpent.planner.context.types import Item
from rpent.planner.context.types import TextPart as CtxTextPart
from rpent.planner.gate import _ToolGate
from rpent.session.capture_hooks import PydanticAICaptureHook

from .conftest import make_policy_tools


def _simple_request() -> Request:
    return Request(
        system="System rules.",
        items=(Item(role="user", parts=(CtxTextPart("Do task."),)),),
    )


def test_pydantic_ai_backend_accepts_python_and_retries_invalid_syntax(
    unsandboxed_worker: Path,
) -> None:
    calls = 0

    def _model_fn(messages: list[Any], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        code = "def broken(:" if calls == 1 else "robo.move(dx=0.1)"
        return ModelResponse(
            parts=[
                TextPart(content=f"attempt {calls}"),
                PydanticToolCallPart(
                    tool_name="python", args={"code": code}, tool_call_id=f"c{calls}"
                ),
            ],
            usage=RequestUsage(input_tokens=50, output_tokens=10),
        )

    tools = make_policy_tools(unsandboxed_worker / "api_ok")
    try:
        gate = _ToolGate(tools)
        gate.begin_turn(turn=1, next_cell_index=1)
        backend = PydanticAIBackend(
            model=FunctionModel(_model_fn), reasoning_effort="none"
        )
        res = asyncio.run(backend.submit(_simple_request(), tool_gate=gate))
    finally:
        tools.close()

    assert res.error is None
    assert res.extra_metadata["status"] == "completed"
    assert res.accepted_code == "robo.move(dx=0.1)"
    assert res.usage["requests"] == 2
    assert res.usage["input_tokens"] == 100 and res.usage["output_tokens"] == 20
    assert gate.rejected_submissions == 1
    assert calls == 2


def test_pydantic_ai_backend_handles_no_code_truncation_overflow_and_errors(
    unsandboxed_worker: Path,
) -> None:
    tools = make_policy_tools(unsandboxed_worker / "api_err")
    try:
        # 1. Plain text response without calling python -> no_code.
        gate1 = _ToolGate(tools)
        gate1.begin_turn(turn=1, next_cell_index=1)
        res1 = asyncio.run(
            PydanticAIBackend(
                model=FunctionModel(
                    lambda m, i: ModelResponse(parts=[TextPart("no code here")])
                )
            ).submit(_simple_request(), tool_gate=gate1)
        )
        assert res1.extra_metadata["status"] == "no_code"
        assert res1.accepted_code is None
        assert res1.text == "no code here"

        # 2. Truncation via finish_reason='length' -> no_code_reason='response_truncated'.
        gate2 = _ToolGate(tools)
        gate2.begin_turn(turn=1, next_cell_index=1)
        res2 = asyncio.run(
            PydanticAIBackend(
                model=FunctionModel(
                    lambda m, i: ModelResponse(
                        parts=[TextPart("cut")], finish_reason="length"
                    )
                )
            ).submit(_simple_request(), tool_gate=gate2)
        )
        assert res2.extra_metadata["status"] == "no_code"
        assert res2.no_code_reason == "response_truncated"
        assert res2.extra_metadata["no_code_reason"] == "response_truncated"

        # 3. UnexpectedModelBehavior token limit truncation.
        def _trunc_fn(m: Any, i: Any) -> ModelResponse:
            raise UnexpectedModelBehavior(
                "Hit token limit before any response was generated"
            )

        gate3 = _ToolGate(tools)
        gate3.begin_turn(turn=1, next_cell_index=1)
        res3 = asyncio.run(
            PydanticAIBackend(model=FunctionModel(_trunc_fn)).submit(
                _simple_request(), tool_gate=gate3
            )
        )
        assert res3.extra_metadata["status"] == "no_code"
        assert res3.no_code_reason == "response_truncated"
        assert res3.extra_metadata["no_code_reason"] == "response_truncated"

        # 4. Provider context window error -> is_context_overflow=True.
        def _overflow_fn(m: Any, i: Any) -> ModelResponse:
            raise RuntimeError("maximum context length exceeded")

        gate4 = _ToolGate(tools)
        gate4.begin_turn(turn=1, next_cell_index=1)
        res4 = asyncio.run(
            PydanticAIBackend(model=FunctionModel(_overflow_fn)).submit(
                _simple_request(), tool_gate=gate4
            )
        )
        assert res4.is_context_overflow is True
        assert res4.extra_metadata["status"] == "token_window_exceeded"

        # 5. Transient 503 error -> is_transient=True.
        def _transient_fn(m: Any, i: Any) -> ModelResponse:
            raise RuntimeError("HTTP 503 Service Unavailable")

        gate5 = _ToolGate(tools)
        gate5.begin_turn(turn=1, next_cell_index=1)
        res5 = asyncio.run(
            PydanticAIBackend(model=FunctionModel(_transient_fn)).submit(
                _simple_request(), tool_gate=gate5
            )
        )
        assert res5.extra_metadata["status"] == "error" and res5.is_transient is True
    finally:
        tools.close()


def test_pydantic_ai_backend_timeout_cancel_and_anthropic_thinking_tool_choice(
    unsandboxed_worker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    async def _slow_fn(m: Any, i: Any) -> ModelResponse:
        await asyncio.sleep(5.0)
        return ModelResponse(parts=[TextPart("late")])

    tools = make_policy_tools(unsandboxed_worker / "api_time")
    try:
        gate = _ToolGate(tools)
        gate.begin_turn(turn=1, next_cell_index=1)
        res = asyncio.run(
            PydanticAIBackend(model=FunctionModel(_slow_fn)).submit(
                _simple_request(), tool_gate=gate, timeout_s=0.05
            )
        )
        assert res.is_timeout is True and res.is_transient is True
        assert "timed out" in (res.error or "")

        # Cancelled backend returns is_cancelled=True immediately.
        backend_c = PydanticAIBackend(model=FunctionModel(_slow_fn))
        backend_c.cancel()
        gate_c = _ToolGate(tools)
        gate_c.begin_turn(turn=1, next_cell_index=1)
        res_c = asyncio.run(backend_c.submit(_simple_request(), tool_gate=gate_c))
        assert res_c.is_cancelled is True
        assert res_c.extra_metadata["status"] == "cancelled"
    finally:
        tools.close()

    # Anthropic with thinking enabled downgrades tool_choice to 'auto'.
    anth_model = AnthropicModel("claude-sonnet-4-5")
    anth_high = PydanticAIBackend(model=anth_model, reasoning_effort="high")
    assert anth_high.requires_auto_tool_choice is True

    anth_none = PydanticAIBackend(model=anth_model, reasoning_effort="none")
    assert anth_none.requires_auto_tool_choice is False


def test_pydantic_ai_backend_validation_capture_hook_and_finish_reason_errors(
    unsandboxed_worker: Path,
) -> None:
    from rpent.session import EnvState
    from rpent.session.planner_capture import start_planner_task

    dummy_model = FunctionModel(
        lambda m, i: ModelResponse(parts=[TextPart(content="ok")])
    )
    with pytest.raises(ValueError, match="unsupported reasoning effort"):
        PydanticAIBackend(model=dummy_model, reasoning_effort="invalid")
    with pytest.raises(ValueError, match="max_tokens must be positive"):
        PydanticAIBackend(model=dummy_model, max_tokens=0)
    with pytest.raises(ValueError, match="timeout_s must be finite and positive"):
        PydanticAIBackend(model=dummy_model, timeout_s=0.0)

    # finish_reason="error" -> transient error; "content_filter" -> non-transient error.
    tools = make_policy_tools(unsandboxed_worker / "api_err_reasons")
    try:
        for reason, expected_transient in (("error", True), ("content_filter", False)):
            gate = _ToolGate(tools)
            gate.begin_turn(turn=1, next_cell_index=1)
            backend = PydanticAIBackend(
                model=FunctionModel(
                    lambda m, i, r=reason: ModelResponse(
                        parts=[TextPart(content="blocked")], finish_reason=r
                    )
                ),
                reasoning_effort="none",
            )
            res = asyncio.run(backend.submit(_simple_request(), tool_gate=gate))
            assert (
                res.extra_metadata["status"] == "error"
                and res.is_transient is expected_transient
            )

        # PydanticAICaptureHook wraps model with CapturingModel and records full
        # pydantic_ai.model_request / model_response payloads compatible with vlm_api.py.
        env_state = EnvState(unsandboxed_worker / "capture_env")
        start_planner_task(
            env_state,
            instruction="test",
            system_prompt="sys",
            config={},
            tools=(),
        )
        cap_hook = PydanticAICaptureHook(env_state, "conv-1")
        cap_backend = PydanticAIBackend(
            model=FunctionModel(
                lambda m, i: ModelResponse(
                    parts=[
                        PydanticToolCallPart(
                            tool_name="python",
                            args={"code": "x = 1"},
                            tool_call_id="cap_call_1",
                        )
                    ]
                )
            ),
            reasoning_effort="none",
        )
        cap_gate = _ToolGate(tools)
        cap_gate.begin_turn(turn=1, next_cell_index=1)
        cap_res = asyncio.run(
            cap_backend.submit(_simple_request(), tool_gate=cap_gate, capture=cap_hook)
        )
        assert (
            cap_res.extra_metadata["status"] == "completed"
            and cap_gate.accepted_tool_capture is not None
        )
        with cap_gate.accepted_tool_capture.bind():
            tools.execute_tool("python", {"code": "x = 1"})
            if not cap_gate.accepted_tool_capture.finished:
                cap_gate.accepted_tool_capture.finish("completed")
        records = env_state.planner_records()
        assert len(records) == 1
        rec = records[0]
        assert rec.request.format == "pydantic_ai.model_request"
        assert rec.request.data is not None
        assert rec.request.completeness == "complete"
        assert rec.response is not None
        assert rec.response.format == "pydantic_ai.model_response"
        assert rec.response.data is not None
        assert rec.response.completeness == "complete"
        assert len(rec.tool_calls) == 1
        assert rec.tool_calls[0].status == "completed"
    finally:
        tools.close()


def test_code_cell_driver_multi_turn_with_real_pydantic_ai_capture_hook(
    unsandboxed_worker: Path,
) -> None:
    """Regression test (F1): turn 2+ must not pass ``Request`` into ``CapturingModel.before_request``."""
    turn_counter = {"n": 0}

    def _model_fn(messages: Any, info: Any) -> ModelResponse:
        del messages, info
        turn_counter["n"] += 1
        if turn_counter["n"] == 1:
            return ModelResponse(
                parts=[
                    PydanticToolCallPart(
                        tool_name="python",
                        args={"code": "x = 1"},
                        tool_call_id="cap_turn_1",
                    )
                ]
            )
        return ModelResponse(
            parts=[
                PydanticToolCallPart(
                    tool_name="python",
                    args={"code": 'robo.finish(status="success", summary="done")'},
                    tool_call_id="cap_turn_2",
                )
            ]
        )

    from rpent.planner.code_cell_driver import _CodeCellDriver
    from rpent.planner.context_planner import ContextPlanner
    from rpent.session import EnvState
    from rpent.session.planner_capture import start_planner_task

    tools = make_policy_tools(unsandboxed_worker / "f1_multi_turn_capture")
    try:
        env_state = EnvState(unsandboxed_worker / "f1_capture_env")
        start_planner_task(
            env_state,
            instruction="two-turn capture test",
            system_prompt="sys",
            config={},
            tools=(),
        )
        cap_hook = PydanticAICaptureHook(env_state, "conv-f1")
        backend = PydanticAIBackend(
            model=FunctionModel(_model_fn),
            reasoning_effort="none",
        )
        planner = ContextPlanner(backend, _CodeCellDriver(capture=cap_hook))
        res = planner.solve(
            system_prompt="Rules.",
            user_message="Do two turns.",
            toolkit=tools,
            max_turns=3,
        )
        assert res.stop_reason == "finish", res
        assert turn_counter["n"] == 2
        records = env_state.planner_records()
        assert len(records) == 2
        for rec in records:
            assert rec.request.format == "pydantic_ai.model_request"
            assert rec.response is not None
            assert rec.response.format == "pydantic_ai.model_response"
    finally:
        tools.close()


def test_pydantic_ai_backend_cancel_propagation_and_repair_exhaustion(
    unsandboxed_worker: Path,
) -> None:
    entered = asyncio.Event()

    async def _slow_model(messages: Any, info: Any) -> ModelResponse:
        entered.set()
        await asyncio.sleep(10.0)
        return ModelResponse(parts=[TextPart(content="late")])

    tools = make_policy_tools(unsandboxed_worker / "api_cancel")
    try:
        backend = PydanticAIBackend(
            model=FunctionModel(_slow_model), reasoning_effort="none"
        )
        gate = _ToolGate(tools)
        gate.begin_turn(turn=1, next_cell_index=1)

        async def _run() -> None:
            task = asyncio.create_task(
                backend.submit(_simple_request(), tool_gate=gate)
            )
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(_run())

        # Exhausting _MAX_REPAIR_ATTEMPTS returns status='invalid_submission'.
        always_bad = PydanticAIBackend(
            model=FunctionModel(
                lambda m, i: ModelResponse(
                    parts=[
                        PydanticToolCallPart(
                            tool_name="python",
                            args={"code": "def broken(:"},
                            tool_call_id="bad_loop",
                        )
                    ]
                )
            ),
            reasoning_effort="none",
        )
        bad_gate = _ToolGate(tools)
        bad_gate.begin_turn(turn=2, next_cell_index=1)
        bad_res = asyncio.run(always_bad.submit(_simple_request(), tool_gate=bad_gate))
        assert bad_res.extra_metadata["status"] == "invalid_submission"

        # Repeated non-dict tool args failing before call_tool -> invalid_submission;
        # repeated empty responses -> no_code.
        bad_args_backend = PydanticAIBackend(
            model=FunctionModel(
                lambda m, i: ModelResponse(
                    parts=[
                        PydanticToolCallPart(
                            tool_name="python",
                            args="not-a-json-object",
                            tool_call_id="bad_args",
                        )
                    ]
                )
            ),
            reasoning_effort="none",
        )
        bad_args_gate = _ToolGate(tools)
        bad_args_gate.begin_turn(turn=3, next_cell_index=1)
        bad_args_res = asyncio.run(
            bad_args_backend.submit(_simple_request(), tool_gate=bad_args_gate)
        )
        assert bad_args_res.extra_metadata["status"] == "invalid_submission"

        empty_backend = PydanticAIBackend(
            model=FunctionModel(lambda m, i: ModelResponse(parts=[])),
            reasoning_effort="none",
        )
        empty_gate = _ToolGate(tools)
        empty_gate.begin_turn(turn=4, next_cell_index=1)
        empty_res = asyncio.run(
            empty_backend.submit(_simple_request(), tool_gate=empty_gate)
        )
        assert empty_res.extra_metadata["status"] == "no_code"

        # Extended thinking lifts max_tokens above Anthropic's thinking budget.
        from pydantic_ai.providers.anthropic import AnthropicProvider

        anthropic_backend = PydanticAIBackend(
            model=AnthropicModel(
                "claude-sonnet-4-5",
                provider=AnthropicProvider(api_key="test-key"),
            ),
            max_tokens=8192,
            reasoning_effort="high",
        )
        assert anthropic_backend._settings["max_tokens"] > 16384
    finally:
        tools.close()
