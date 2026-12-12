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

"""Behavioral tests for ``ApiStatelessBackend`` (CachePoint, Thinking, Compile Repair, Capture)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic_ai import (
    BinaryContent,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.messages import CachePoint, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from rpent.planner.model_settings import ModelRequestOverrides
from rpent.planner.stateless.backends.api import (
    ApiStatelessBackend,
    resolve_stateless_api_request,
)
from rpent.planner.stateless.contracts import (
    InputTokenBudgetExceeded,
    TurnImage,
)

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00"
    b"\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_api_backend_inserts_cache_point_between_static_and_dynamic_parts() -> None:
    seen_messages: list[list[Any]] = []

    def _fn(messages: list[Any], info: AgentInfo) -> ModelResponse:
        seen_messages.append(list(messages))
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="python",
                    args={"code": "x = 1\n"},
                    tool_call_id="call_1",
                )
            ],
            usage=RequestUsage(input_tokens=50, cache_read_tokens=40, output_tokens=10),
        )

    backend = ApiStatelessBackend(
        model=FunctionModel(_fn),
        reasoning_effort="high",
    )
    res = asyncio.run(
        backend.submit_turn(
            turn=1,
            next_cell_index=1,
            system_prompt="SYS",
            static_user_text="STATIC_HISTORY",
            dynamic_user_text="DYNAMIC_OBS",
            images=[TurnImage(label="front", data=_TINY_PNG)],
        )
    )
    assert res.status == "completed"
    assert res.code == "x = 1\n"
    assert res.cached_input_tokens == 40
    assert res.tool_call_id == "call_1"

    first_req = seen_messages[0][0]
    assert isinstance(first_req, ModelRequest)
    user_part = first_req.parts[0]
    assert isinstance(user_part, UserPromptPart)
    content = list(user_part.content)
    assert content[0] == "STATIC_HISTORY"
    assert isinstance(content[1], CachePoint)
    assert content[2] == "DYNAMIC_OBS"
    assert content[3] == "[front]"
    assert isinstance(content[4], BinaryContent)


def test_api_backend_compile_repair_preserves_bad_code_and_succeeds() -> None:
    calls: list[list[Any]] = []

    def _fn(messages: list[Any], info: AgentInfo) -> ModelResponse:
        calls.append(list(messages))
        if len(calls) == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="python",
                        args={"code": "def broken(:\n"},
                        tool_call_id="bad_1",
                    )
                ]
            )
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="python",
                    args={"code": "def fixed():\n    return 1\n"},
                    tool_call_id="good_2",
                )
            ]
        )

    backend = ApiStatelessBackend(model=FunctionModel(_fn))
    res = asyncio.run(
        backend.submit_turn(
            turn=1,
            next_cell_index=1,
            system_prompt="SYS",
            static_user_text="HIST",
            dynamic_user_text="OBS",
            images=[],
        )
    )
    assert res.status == "completed"
    assert res.code == "def fixed():\n    return 1\n"
    assert res.requests == 2
    assert len(res.submission_attempts) == 1
    assert "SyntaxError" in res.submission_attempts[0]["result"]["error"]

    # Second request must carry the failed ModelResponse + ToolReturnPart with error.
    second_msgs = calls[1]
    assert len(second_msgs) == 3
    assert isinstance(second_msgs[1], ModelResponse)
    assert isinstance(second_msgs[2], ModelRequest)
    ret_part = second_msgs[2].parts[0]
    assert isinstance(ret_part, ToolReturnPart)
    assert ret_part.content["accepted"] is False
    assert "SyntaxError" in ret_part.content["error"]


def test_api_backend_no_code_returns_assistant_text() -> None:
    def _fn(messages: list[Any], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="I think we are done.")])

    backend = ApiStatelessBackend(model=FunctionModel(_fn))
    res = asyncio.run(
        backend.submit_turn(
            turn=1,
            next_cell_index=1,
            system_prompt="SYS",
            static_user_text="HIST",
            dynamic_user_text="OBS",
            images=[],
        )
    )
    assert res.status == "no_code"
    assert res.code is None
    assert res.assistant_text == "I think we are done."


def test_api_backend_token_budget_exceeded_fails_closed() -> None:
    def _fn(messages: list[Any], info: AgentInfo) -> ModelResponse:
        raise AssertionError("model should not be called when over budget")

    backend = ApiStatelessBackend(model=FunctionModel(_fn), max_input_tokens=5)
    with pytest.raises(InputTokenBudgetExceeded):
        asyncio.run(
            backend.submit_turn(
                turn=1,
                next_cell_index=1,
                system_prompt="SYS" * 50,
                static_user_text="HIST" * 50,
                dynamic_user_text="OBS",
                images=[],
            )
        )


def test_api_backend_anthropic_settings_disable_auto_cache_messages_and_set_thinking() -> None:
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider

    model = AnthropicModel(
        "claude-sonnet-4-5", provider=AnthropicProvider(api_key="sk-test")
    )
    backend = ApiStatelessBackend(
        model=model,
        max_tokens=2048,
        reasoning_effort="high",
    )
    assert backend._tool_choice == "auto"
    settings = backend._build_request_settings()
    assert settings["anthropic_cache_messages"] is False
    assert settings["anthropic_cache_instructions"] is True
    assert settings["anthropic_cache_tool_definitions"] is True
    assert settings["thinking"] == "high"
    assert settings["tool_choice"] == "auto"
    assert "tool_choice" not in settings.get("extra_body", {})


def test_api_backend_anthropic_without_thinking_forces_python_tool_choice() -> None:
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider

    model = AnthropicModel(
        "claude-sonnet-4-5", provider=AnthropicProvider(api_key="sk-test")
    )
    backend = ApiStatelessBackend(
        model=model,
        max_tokens=2048,
        reasoning_effort="none",
    )
    assert backend._tool_choice == "python"
    settings = backend._build_request_settings()
    assert settings["anthropic_cache_messages"] is False
    assert settings["thinking"] is False
    assert settings["tool_choice"] == ["python"]
    assert "tool_choice" not in settings.get("extra_body", {})

    settings_with_ops = backend._build_request_settings(has_operator_tools=True)
    assert settings_with_ops["tool_choice"] == "required"


def test_resolve_stateless_api_request_honors_tool_choice_auto() -> None:
    resolved = resolve_stateless_api_request(
        reasoning_effort="medium",
        model_overrides=ModelRequestOverrides(tool_choice="auto"),
    )
    assert resolved.tool_choice == "auto"
    assert resolved.effective_reasoning_effort == "medium"


def test_api_backend_adapt_system_prompt_appends_guidance_only_for_auto_tool_choice() -> (
    None
):
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider

    from rpent.prompt.stateless_code import PYTHON_TOOL_FORMAT_GUIDANCE

    def _noop(messages: list[Any], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(content="noop")])

    raw = "You are a robot controller.\n"

    # Forced tool_choice="python" does NOT append PYTHON_TOOL_FORMAT_GUIDANCE.
    forced_backend = ApiStatelessBackend(model=FunctionModel(_noop))
    assert forced_backend._tool_choice == "python"
    assert PYTHON_TOOL_FORMAT_GUIDANCE not in forced_backend.adapt_system_prompt(raw)

    # Explicit tool_choice="auto" appends PYTHON_TOOL_FORMAT_GUIDANCE.
    auto_backend = ApiStatelessBackend(
        model=FunctionModel(_noop),
        model_overrides=ModelRequestOverrides(tool_choice="auto"),
    )
    assert auto_backend._tool_choice == "auto"
    assert PYTHON_TOOL_FORMAT_GUIDANCE in auto_backend.adapt_system_prompt(raw)

    # Anthropic + thinking downgrades to "auto" and appends PYTHON_TOOL_FORMAT_GUIDANCE.
    anth_model = AnthropicModel(
        "claude-sonnet-4-5", provider=AnthropicProvider(api_key="sk-test")
    )
    anth_thinking = ApiStatelessBackend(model=anth_model, reasoning_effort="high")
    assert anth_thinking._tool_choice == "auto"
    assert PYTHON_TOOL_FORMAT_GUIDANCE in anth_thinking.adapt_system_prompt(raw)

    # Anthropic without thinking keeps forced "python" and omits guidance.
    anth_no_thinking = ApiStatelessBackend(model=anth_model, reasoning_effort="none")
    assert anth_no_thinking._tool_choice == "python"
    assert PYTHON_TOOL_FORMAT_GUIDANCE not in anth_no_thinking.adapt_system_prompt(raw)


def test_api_backend_openai_responses_and_google_models_receive_native_tool_choice() -> (
    None
):
    from pydantic_ai.models.google import GoogleModel
    from pydantic_ai.models.openai import OpenAIResponsesModel
    from pydantic_ai.providers.google import GoogleProvider
    from pydantic_ai.providers.openai import OpenAIProvider

    models = [
        OpenAIResponsesModel("gpt-5", provider=OpenAIProvider(api_key="sk-test")),
        GoogleModel("gemini-2.5-pro", provider=GoogleProvider(api_key="sk-test")),
    ]
    for model in models:
        backend = ApiStatelessBackend(model=model, reasoning_effort="high")
        assert backend._tool_choice == "python"

        forced = backend._build_request_settings(has_operator_tools=False)
        assert forced["tool_choice"] == ["python"]
        assert "tool_choice" not in forced.get("extra_body", {})

        with_ops = backend._build_request_settings(has_operator_tools=True)
        assert with_ops["tool_choice"] == "required"

        auto_backend = ApiStatelessBackend(
            model=model,
            reasoning_effort="high",
            model_overrides=ModelRequestOverrides(tool_choice="auto"),
        )
        assert auto_backend._build_request_settings()["tool_choice"] == "auto"


def test_api_backend_operator_tools_execute_intra_turn_then_accept_python() -> None:
    from pydantic_ai import ToolDefinition

    seen_tool_names: list[list[str]] = []
    seen_messages: list[list[Any]] = []
    executed: list[tuple[str, dict[str, Any]]] = []

    def _fn(messages: list[Any], info: AgentInfo) -> ModelResponse:
        seen_tool_names.append([t.name for t in info.function_tools])
        seen_messages.append(list(messages))
        if len(seen_messages) == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="ask_operator",
                        args={"question": "confirm grasp?"},
                        tool_call_id="op_1",
                    )
                ]
            )
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="python",
                    args={"code": "x = 2\n"},
                    tool_call_id="py_1",
                )
            ]
        )

    def _exec_op(name: str, args: dict[str, Any]) -> dict[str, Any]:
        executed.append((name, dict(args)))
        return {"approved": True, "echo": args["question"]}

    op_tool = ToolDefinition(
        name="ask_operator",
        description="Ask the human operator a question.",
        parameters_json_schema={
            "type": "object",
            "properties": {"question": {"type": "string"}},
            "required": ["question"],
        },
    )

    backend = ApiStatelessBackend(model=FunctionModel(_fn))
    res = asyncio.run(
        backend.submit_turn(
            turn=1,
            next_cell_index=1,
            system_prompt="SYS",
            static_user_text="HIST",
            dynamic_user_text="OBS",
            images=[],
            operator_tools=[op_tool],
            execute_operator_tool=_exec_op,
        )
    )
    assert res.status == "completed"
    assert res.code == "x = 2\n"
    assert res.tool_call_id == "py_1"
    assert res.requests == 2
    assert executed == [("ask_operator", {"question": "confirm grasp?"})]
    assert seen_tool_names[0] == ["python", "ask_operator"]

    # Second request includes the ToolReturnPart from the operator tool call.
    second_msgs = seen_messages[1]
    assert isinstance(second_msgs[-1], ModelRequest)
    ret_part = second_msgs[-1].parts[0]
    assert isinstance(ret_part, ToolReturnPart)
    assert ret_part.tool_name == "ask_operator"
    assert ret_part.tool_call_id == "op_1"
    assert ret_part.content == {"approved": True, "echo": "confirm grasp?"}


def test_estimate_request_input_tokens_counts_binary_content_images_as_1200_each() -> (
    None
):
    from rpent.planner.stateless.backends.api import (
        IMAGE_TOKEN_ESTIMATE,
        _estimate_request_input_tokens,
    )

    assert IMAGE_TOKEN_ESTIMATE == 1200

    text_only = ModelRequest(parts=[UserPromptPart(content=["hello world"])])
    one_img = ModelRequest(
        parts=[
            UserPromptPart(
                content=[
                    "hello world",
                    BinaryContent(data=_TINY_PNG, media_type="image/png"),
                ]
            )
        ]
    )
    three_imgs = ModelRequest(
        parts=[
            UserPromptPart(
                content=[
                    "hello world",
                    BinaryContent(data=_TINY_PNG, media_type="image/png"),
                    BinaryContent(data=_TINY_PNG, media_type="image/png"),
                    BinaryContent(data=_TINY_PNG, media_type="image/png"),
                ]
            )
        ]
    )

    base = _estimate_request_input_tokens([text_only])
    assert _estimate_request_input_tokens([one_img]) == base + 1200
    assert _estimate_request_input_tokens([three_imgs]) == base + 3600


def test_api_backend_timeout_during_multi_request_turn_preserves_observed_usage() -> (
    None
):
    calls = 0

    async def _fn(messages: list[Any], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="python",
                        args={"code": "def broken(:\n"},
                        tool_call_id="bad_1",
                    )
                ],
                usage=RequestUsage(
                    input_tokens=120,
                    cache_read_tokens=45,
                    output_tokens=20,
                ),
            )
        await asyncio.sleep(1.0)
        return ModelResponse(parts=[TextPart(content="late")])

    backend = ApiStatelessBackend(model=FunctionModel(_fn))
    res = asyncio.run(
        backend.submit_turn(
            turn=1,
            next_cell_index=1,
            system_prompt="SYS",
            static_user_text="HIST",
            dynamic_user_text="OBS",
            images=[],
            timeout_s=0.05,
        )
    )
    assert res.status == "error"
    assert res.retryable is True
    assert res.error is not None and "TimeoutError" in res.error
    assert res.requests == 1
    assert res.input_tokens == 120
    assert res.cached_input_tokens == 45
    assert res.output_tokens == 20


def test_api_backend_malformed_python_tool_args_recorded_in_submission_attempts() -> (
    None
):
    calls = 0

    def _fn(messages: list[Any], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="python",
                        args="{not valid json",
                        tool_call_id="bad_json",
                    )
                ]
            )
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="python",
                    args={"code": "z = 3\n"},
                    tool_call_id="good_json",
                )
            ]
        )

    backend = ApiStatelessBackend(model=FunctionModel(_fn))
    res = asyncio.run(
        backend.submit_turn(
            turn=1,
            next_cell_index=1,
            system_prompt="SYS",
            static_user_text="HIST",
            dynamic_user_text="OBS",
            images=[],
        )
    )
    assert res.status == "completed"
    assert res.code == "z = 3\n"
    assert res.requests == 2
    assert len(res.submission_attempts) == 1
    attempt = res.submission_attempts[0]
    assert attempt["arguments"] == "{not valid json"
    assert attempt["result"]["accepted"] is False
    assert "Invalid tool arguments" in attempt["result"]["error"]
