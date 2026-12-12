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

"""Async stateless code-submission backend over Pydantic AI / OpenAI-compatible APIs."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

from rpent.planner.model_settings import (
    ModelRequestOverrides,
    build_model_settings,
    should_omit_reasoning_effort,
    validate_reasoning_overrides,
)
from rpent.planner.stateless.contracts import (
    DEFAULT_MAX_INPUT_TOKENS,
    DEFAULT_MAX_SUBMISSION_RETRIES,
    PYTHON_TOOL_DESCRIPTION,
    PYTHON_TOOL_NAME,
    PYTHON_TOOL_SCHEMA,
    BackendTurnResult,
    CodeSubmission,
    InputTokenBudgetExceeded,
    ToolCallRecord,
    TurnImage,
    estimate_tokens,
)
from rpent.planner.stateless.retry import (
    AsyncTimeout,
    classify_error,
    is_capacity_error,
)
from rpent.prompt.stateless_code import adapt_stateless_system_prompt
from rpent.tools.base import finish_payload
from rpent.utils.logging import get_logger

if TYPE_CHECKING:
    from pydantic_ai import ModelMessage
    from pydantic_ai.models import Model, ModelRequestParameters

    from rpent.session import EnvState
    from rpent.session.env_capture import ToolCallCapture

logger = get_logger("stateless.api")

StatelessToolChoice = Literal["auto", "python"]
_MAX_REPAIR_ATTEMPTS = DEFAULT_MAX_SUBMISSION_RETRIES
_MAX_OPERATOR_STEPS = 8


@dataclass(frozen=True)
class ResolvedStatelessApiRequest:
    """Resolved stateless API request options shared by validation and backend."""

    tool_choice: StatelessToolChoice
    effective_reasoning_effort: str | None


def resolve_stateless_api_request(
    *,
    reasoning_effort: str | None = None,
    model_overrides: ModelRequestOverrides | None = None,
) -> ResolvedStatelessApiRequest:
    """Resolve stateless API ``tool_choice`` and ``reasoning_effort`` fail-closed."""
    validate_reasoning_overrides(reasoning_effort, model_overrides)
    tool_choice: StatelessToolChoice = (
        "auto"
        if model_overrides is not None and model_overrides.tool_choice == "auto"
        else "python"
    )
    effective_reasoning_effort: str | None = (
        None
        if should_omit_reasoning_effort(reasoning_effort, model_overrides)
        else reasoning_effort
    )
    return ResolvedStatelessApiRequest(
        tool_choice=tool_choice,
        effective_reasoning_effort=effective_reasoning_effort,
    )


def _estimate_request_input_tokens(
    messages: Sequence[ModelMessage],
    *,
    model_request_parameters: ModelRequestParameters | None = None,
) -> int:
    """Estimate input tokens as total UTF-8 text/tool-call bytes ``// 3``."""
    from pydantic_ai import (
        BinaryContent,
        ModelRequest,
        ModelResponse,
        TextPart,
        ThinkingPart,
        ToolCallPart,
        ToolReturnPart,
    )
    from pydantic_ai.messages import (
        CachePoint,
        ImageUrl,
        RetryPromptPart,
        SystemPromptPart,
        TextContent,
        UserPromptPart,
    )

    image_count = 0

    def _collect(value: Any, parts: list[str]) -> None:
        nonlocal image_count
        if value is None or isinstance(value, CachePoint):
            return
        if isinstance(value, (ImageUrl, BinaryContent)):
            image_count += 1
            return
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, TextContent):
            parts.append(value.content)
        elif isinstance(value, (list, tuple)):
            for item in value:
                _collect(item, parts)
        else:
            parts.append(json.dumps(value, ensure_ascii=False, default=str))

    text_parts: list[str] = []
    if model_request_parameters is not None:
        for item in model_request_parameters.instruction_parts or ():
            if isinstance(item.content, str) and item.content:
                text_parts.append(item.content)

    for message in messages:
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, SystemPromptPart):
                    if part.content:
                        text_parts.append(part.content)
                elif isinstance(
                    part, (UserPromptPart, ToolReturnPart, RetryPromptPart)
                ):
                    _collect(part.content, text_parts)
        elif isinstance(message, ModelResponse):
            for part in message.parts:
                if isinstance(part, (TextPart, ThinkingPart)):
                    if part.content:
                        text_parts.append(part.content)
                elif isinstance(part, ToolCallPart):
                    args = part.args
                    args_text = (
                        args
                        if isinstance(args, str)
                        else json.dumps(args, ensure_ascii=False, default=str)
                    )
                    text_parts.append(
                        json.dumps(
                            {"name": part.tool_name, "arguments": args_text},
                            ensure_ascii=False,
                        )
                    )

    return estimate_tokens(*text_parts, image_count=image_count)


@dataclass
class _TurnUsage:
    started: float = field(default_factory=time.monotonic)
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0
    requests: int = 0
    assistant_texts: list[str] = field(default_factory=list)
    operator_tool_calls: list[ToolCallRecord] = field(default_factory=list)


def _extract_reasoning_tokens(usage: Any) -> int:
    details = getattr(usage, "details", None)
    if isinstance(details, dict):
        for key in ("reasoning_tokens", "thoughts_tokens", "thinking_tokens"):
            val = details.get(key)
            if isinstance(val, int) and val > 0:
                return val
    return 0


class ApiStatelessBackend:
    """Native async stateless submission backend over any Pydantic AI ``Model``."""

    transport_name = "api"
    supports_operator_tools: bool = True

    def __init__(
        self,
        *,
        model: Model,
        max_tokens: int = 8192,
        reasoning_effort: str = "none",
        model_overrides: ModelRequestOverrides | None = None,
        max_input_tokens: int = DEFAULT_MAX_INPUT_TOKENS,
        no_images: bool = False,
        timeout_s: float = 600.0,
    ) -> None:
        self.model = model
        self.model_name = str(model.model_name or "")
        self.max_tokens = max_tokens
        self.reasoning_effort = reasoning_effort
        self.model_overrides = model_overrides
        self.resolved_request = resolve_stateless_api_request(
            reasoning_effort=reasoning_effort,
            model_overrides=model_overrides,
        )
        self._tool_choice: StatelessToolChoice = self._compute_effective_tool_choice()
        self.max_input_tokens = max_input_tokens
        self.no_images = no_images
        self.timeout_s = timeout_s
        self._submission = CodeSubmission()
        self._capture: Any = None
        self._cancel_event = threading.Event()
        self._active_lock = threading.Lock()
        self._active_loop: asyncio.AbstractEventLoop | None = None
        self._active_task: asyncio.Task[Any] | None = None
        self._closed = False

    def attach_capture(self, state: EnvState | None, conversation_id: str) -> None:
        """Wrap the underlying model in ``CapturingModel`` for ``planners.jsonl``."""
        if state is None or state.get_task() is None:
            self._capture = None
            return
        from rpent.session.planner_capture import CapturingModel

        self._capture = CapturingModel(self.model, state, conversation_id)

    def cancel(self) -> None:
        self._cancel_event.set()
        with self._active_lock:
            loop = self._active_loop
            task = self._active_task
        if loop is not None and task is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    async def aclose(self) -> None:
        self._closed = True
        self.cancel()
        self._submission.close()

    def _is_anthropic_model(self) -> bool:
        try:
            from pydantic_ai.models.anthropic import AnthropicModel

            if isinstance(self.model, AnthropicModel):
                return True
        except Exception:
            pass
        cls_name = type(self.model).__name__.lower()
        system_name = str(getattr(self.model, "system", "") or "").lower()
        return "anthropic" in cls_name or "anthropic" in system_name

    def validate_policy_tools(self, policy_tools: Any) -> None:
        return None

    def _thinking_enabled(self) -> bool:
        extra_body = (
            self.model_overrides.extra_body
            if self.model_overrides is not None
            else None
        )
        if isinstance(extra_body, Mapping):
            explicit_thinking = extra_body.get("thinking")
            if isinstance(explicit_thinking, Mapping):
                thinking_type = explicit_thinking.get("type")
                if thinking_type is None:
                    return False
                if (
                    isinstance(thinking_type, str)
                    and thinking_type.strip().lower() == "disabled"
                ):
                    return False
                return True
        eff = self.resolved_request.effective_reasoning_effort
        return eff is not None and eff != "none"

    def _compute_effective_tool_choice(self) -> StatelessToolChoice:
        if self.resolved_request.tool_choice == "auto":
            return "auto"
        thinking_enabled = self._thinking_enabled()
        if self._is_anthropic_model() and thinking_enabled:
            logger.info(
                "Downgrading API tool_choice from 'python' to 'auto' for Anthropic "
                "model %r because extended thinking is enabled",
                self.model_name,
            )
            return "auto"
        profile = getattr(self.model, "profile", None)
        if isinstance(profile, Mapping):
            if profile.get("supports_forced_tool_choice", True) is False:
                logger.info(
                    "Downgrading API tool_choice from 'python' to 'auto' for model %r "
                    "(profile does not support forced tool choice)",
                    self.model_name,
                )
                return "auto"
            if (
                thinking_enabled
                and profile.get("supports_forced_tool_choice_with_thinking", True)
                is False
            ):
                logger.info(
                    "Downgrading API tool_choice from 'python' to 'auto' for model %r "
                    "(profile does not support forced tool choice with thinking)",
                    self.model_name,
                )
                return "auto"
        return "python"

    def adapt_system_prompt(self, raw_system_prompt: str) -> str:
        """Adapt the shared stateless system prompt for the API transport."""
        return adapt_stateless_system_prompt(
            raw_system_prompt,
            transport=self.transport_name,
            python_tool_format=(self._tool_choice == "auto"),
        )

    def _build_request_settings(self, *, has_operator_tools: bool = False) -> Any:
        settings = build_model_settings(
            self.model,
            self.max_tokens,
            self.reasoning_effort,
            overrides=self.model_overrides,
            default_parallel_tool_calls=False,
            anthropic_cache_messages=False,
            include_thinking=True,
        )
        if not self._thinking_enabled() and settings.get("thinking") not in (
            None,
            False,
        ):
            settings = {k: v for k, v in settings.items() if k != "thinking"}
        if self._tool_choice == "python":
            tool_choice: Any = (
                "required" if has_operator_tools else [PYTHON_TOOL_NAME]
            )
            settings = {**settings, "tool_choice": tool_choice}
        else:
            settings = {**settings, "tool_choice": "auto"}
        return settings

    def _build_request_parameters(
        self,
        system_prompt: str,
        *,
        operator_tools: Sequence[Any] = (),
    ) -> ModelRequestParameters:
        from pydantic_ai import ToolDefinition
        from pydantic_ai.messages import InstructionPart
        from pydantic_ai.models import ModelRequestParameters

        python_tool = ToolDefinition(
            name=PYTHON_TOOL_NAME,
            description=PYTHON_TOOL_DESCRIPTION,
            parameters_json_schema=PYTHON_TOOL_SCHEMA,
        )
        function_tools: list[ToolDefinition] = [python_tool]
        seen_names = {PYTHON_TOOL_NAME}
        for tool in operator_tools:
            if isinstance(tool, ToolDefinition):
                if tool.name not in seen_names:
                    function_tools.append(tool)
                    seen_names.add(tool.name)
                continue
            name = str(getattr(tool, "name", "") or "")
            if not name or name in seen_names:
                continue
            description = str(getattr(tool, "description", "") or "")
            schema = (
                tool.input_schema
                if hasattr(tool, "input_schema")
                else getattr(
                    tool,
                    "parameters_json_schema",
                    {"type": "object", "properties": {}},
                )
            )
            function_tools.append(
                ToolDefinition(
                    name=name,
                    description=description,
                    parameters_json_schema=dict(schema),
                )
            )
            seen_names.add(name)
        instruction_parts = (
            [InstructionPart(content=system_prompt)] if system_prompt else []
        )
        return ModelRequestParameters(
            function_tools=function_tools,
            allow_text_output=True,
            instruction_parts=instruction_parts,
        )

    def _build_initial_user_message(
        self,
        *,
        static_user_text: str,
        dynamic_user_text: str,
        images: Sequence[TurnImage],
    ) -> ModelMessage:
        from pydantic_ai import BinaryContent, ModelRequest
        from pydantic_ai.messages import CachePoint, UserPromptPart

        content: list[Any] = []
        if static_user_text:
            content.append(static_user_text)
            content.append(CachePoint())
        if dynamic_user_text:
            content.append(dynamic_user_text)
        if not self.no_images:
            for img in images:
                if img.label:
                    content.append(f"[{img.label}]")
                content.append(
                    BinaryContent(data=img.data, media_type=img.media_type)
                )
        if not content:
            content.append("")
        return ModelRequest(parts=[UserPromptPart(content=content)])

    async def submit_turn(
        self,
        *,
        turn: int,
        next_cell_index: int,
        system_prompt: str,
        static_user_text: str,
        dynamic_user_text: str,
        images: Sequence[TurnImage],
        timeout_s: float | None = None,
        operator_tools: Sequence[Any] = (),
        execute_operator_tool: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> BackendTurnResult:
        effective_timeout_s = self.timeout_s if timeout_s is None else float(timeout_s)
        if self._cancel_event.is_set() or self._closed:
            return BackendTurnResult(
                code=None, status="cancelled", error="cancelled", elapsed_s=0.0
            )

        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        usage = _TurnUsage()
        with self._active_lock:
            self._active_loop = loop
            self._active_task = task
        try:
            async with AsyncTimeout(effective_timeout_s):
                return await self._submit_turn_inner(
                    turn=turn,
                    next_cell_index=next_cell_index,
                    system_prompt=system_prompt,
                    static_user_text=static_user_text,
                    dynamic_user_text=dynamic_user_text,
                    images=images,
                    usage=usage,
                    operator_tools=operator_tools,
                    execute_operator_tool=execute_operator_tool,
                )
        except asyncio.CancelledError:
            return self._make_result(
                code=None,
                usage=usage,
                status="cancelled",
                error="cancelled",
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            return self._make_result(
                code=None,
                usage=usage,
                status="error",
                error=f"TimeoutError: API turn timed out after {effective_timeout_s:g}s",
                retryable=True,
                metadata={"exception_type": type(exc).__name__},
            )
        finally:
            self._submission.close()
            with self._active_lock:
                self._active_loop = None
                self._active_task = None

    async def _handle_operator_tool_call(
        self,
        call: Any,
        *,
        turn: int,
        run_id: str,
        run_step: int,
        execute_operator_tool: Callable[[str, dict[str, Any]], Any] | None,
    ) -> tuple[Any, ToolCallRecord, bool]:
        from pydantic_ai import ToolReturnPart

        try:
            parsed_args = call.args_as_dict(raise_if_invalid=True)
        except Exception as exc:
            raw_args = call.args
            record_args: dict[str, Any] = (
                dict(raw_args) if isinstance(raw_args, Mapping) else {"_raw": raw_args}
            )
            op_content: Any = {"error": f"Invalid tool arguments: {exc}"}
        else:
            record_args = dict(parsed_args) if isinstance(parsed_args, Mapping) else {}
            if execute_operator_tool is None:
                op_content = {
                    "error": (
                        f"No executor configured for operator tool {call.tool_name!r}"
                    )
                }
            else:
                try:
                    raw_result = await asyncio.to_thread(
                        execute_operator_tool,
                        call.tool_name,
                        parsed_args,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    op_content = {"error": f"{type(exc).__name__}: {exc}"}
                else:
                    if hasattr(raw_result, "to_dict"):
                        op_content = raw_result.to_dict()
                    elif (
                        isinstance(raw_result, (dict, list, str, int, float, bool))
                        or raw_result is None
                    ):
                        op_content = raw_result
                    else:
                        op_content = str(raw_result)

        is_err = isinstance(op_content, dict) and bool(op_content.get("error"))
        if self._capture is not None:
            call_ctx = SimpleNamespace(
                run_id=run_id,
                run_step=run_step,
                tool_call_id=call.tool_call_id,
            )
            cap_handle = self._capture.calls.get((run_id, run_step, call.tool_call_id))
            if cap_handle is not None:
                feedback_payload = (
                    op_content
                    if isinstance(op_content, dict)
                    else {"result": op_content}
                )
                self._capture.feedback(
                    call_ctx,
                    "rpent.stateless.operator_tool",
                    feedback_payload,
                )
                cap_handle.finish(
                    "failed" if is_err else "completed",
                    str(op_content.get("error")) if is_err else None,
                )

        record = ToolCallRecord(
            turn=turn,
            tool_name=call.tool_name,
            arguments=record_args,
            result=op_content,
            is_error=is_err,
        )
        is_terminal_finish = (
            isinstance(op_content, dict)
            and finish_payload(call.tool_name, op_content, is_error=is_err) is not None
        )
        return_part = ToolReturnPart(
            tool_name=call.tool_name,
            content=op_content,
            tool_call_id=call.tool_call_id,
        )
        return return_part, record, is_terminal_finish

    def _handle_python_submission_call(
        self,
        call: Any,
        *,
        run_id: str,
        run_step: int,
    ) -> tuple[dict[str, Any], ToolCallCapture | None]:
        try:
            parsed_args = call.args_as_dict(raise_if_invalid=True)
        except Exception as exc:
            receipt: dict[str, Any] = {
                "accepted": False,
                "error": f"Invalid tool arguments: {exc}",
                "motion_attempted": False,
            }
            if call.tool_name == PYTHON_TOOL_NAME:
                self._submission.attempts.append(
                    {"arguments": call.args, "result": dict(receipt)}
                )
        else:
            receipt = self._submission.submit(call.tool_name, parsed_args)

        accepted_capture: ToolCallCapture | None = None
        if self._capture is not None:
            call_ctx = SimpleNamespace(
                run_id=run_id,
                run_step=run_step,
                tool_call_id=call.tool_call_id,
            )
            cap_handle = self._capture.calls.get((run_id, run_step, call.tool_call_id))
            if receipt.get("accepted"):
                accepted_capture = cap_handle
                if cap_handle is not None:
                    self._capture.feedback(
                        call_ctx, "rpent.stateless.submission", receipt
                    )
            elif cap_handle is not None:
                self._capture.feedback(
                    call_ctx, "rpent.stateless.submission", receipt
                )
                cap_handle.finish("failed", receipt.get("error") or "rejected")
        return receipt, accepted_capture

    async def _submit_turn_inner(
        self,
        *,
        turn: int,
        next_cell_index: int,
        system_prompt: str,
        static_user_text: str,
        dynamic_user_text: str,
        images: Sequence[TurnImage],
        usage: _TurnUsage,
        operator_tools: Sequence[Any] = (),
        execute_operator_tool: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> BackendTurnResult:
        from pydantic_ai import ModelRequest, TextPart, ToolCallPart, ToolReturnPart

        self._submission.begin(turn=turn, next_cell_index=next_cell_index)
        active_model = self._capture if self._capture is not None else self.model
        req_params = self._build_request_parameters(
            system_prompt, operator_tools=operator_tools
        )
        operator_tool_names = frozenset(
            td.name
            for td in req_params.function_tools
            if td.name != PYTHON_TOOL_NAME
        )
        settings = self._build_request_settings(
            has_operator_tools=bool(operator_tool_names)
        )
        messages: list[ModelMessage] = [
            self._build_initial_user_message(
                static_user_text=static_user_text,
                dynamic_user_text=dynamic_user_text,
                images=images,
            )
        ]
        run_id = f"stateless_turn_{turn:04d}"
        accepted_capture: ToolCallCapture | None = None
        run_step = 0
        repair_attempts = 0
        operator_steps = 0

        try:
            while True:
                estimated = _estimate_request_input_tokens(
                    messages, model_request_parameters=req_params
                )
                if estimated > self.max_input_tokens:
                    partial = self._make_result(
                        code=None,
                        usage=usage,
                        status="token_window_exceeded",
                        error=(
                            f"token_window_exceeded: estimated_input_tokens={estimated} "
                            f"limit={self.max_input_tokens}"
                        ),
                    )
                    raise InputTokenBudgetExceeded(
                        estimated_tokens=estimated,
                        limit=self.max_input_tokens,
                        partial_result=partial,
                    )

                if self._capture is not None:
                    self._capture.before_request(
                        SimpleNamespace(run_id=run_id, run_step=run_step)
                    )

                try:
                    response = await active_model.request(
                        messages, settings, req_params
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    kind = classify_error(exc)
                    cap = is_capacity_error(exc)
                    return self._make_result(
                        code=None,
                        usage=usage,
                        status="error",
                        error=f"{type(exc).__name__}: {exc}",
                        retryable=(kind == "transient" or cap),
                        is_capacity=cap,
                    )

                usage.requests += 1
                if response.usage is not None:
                    usage.input_tokens += int(response.usage.input_tokens or 0)
                    usage.cached_input_tokens += int(
                        getattr(response.usage, "cache_read_tokens", 0) or 0
                    )
                    usage.output_tokens += int(response.usage.output_tokens or 0)
                    usage.reasoning_output_tokens += _extract_reasoning_tokens(
                        response.usage
                    )

                tool_calls: list[ToolCallPart] = []
                for part in response.parts:
                    if isinstance(part, TextPart) and part.content:
                        usage.assistant_texts.append(part.content)
                    elif isinstance(part, ToolCallPart):
                        tool_calls.append(part)

                if not tool_calls:
                    return self._make_result(
                        code=None,
                        usage=usage,
                        status="no_code",
                    )

                return_parts: list[Any] = []
                accepted_tool_call_id: str | None = None
                saw_operator_call = False
                saw_invalid_submission = False

                for call in tool_calls:
                    if call.tool_name in operator_tool_names:
                        saw_operator_call = True
                        return_part, record, is_terminal_finish = (
                            await self._handle_operator_tool_call(
                                call,
                                turn=turn,
                                run_id=run_id,
                                run_step=run_step,
                                execute_operator_tool=execute_operator_tool,
                            )
                        )
                        usage.operator_tool_calls.append(record)
                        if is_terminal_finish:
                            if self._capture is not None:
                                self._capture.settle(
                                    run_id,
                                    "Closed after terminal operator tool verdict.",
                                )
                            return self._make_result(
                                code=None,
                                usage=usage,
                                status="completed",
                            )
                        return_parts.append(return_part)
                        continue

                    receipt, call_capture = self._handle_python_submission_call(
                        call, run_id=run_id, run_step=run_step
                    )
                    if receipt.get("accepted"):
                        accepted_capture = call_capture
                        accepted_tool_call_id = call.tool_call_id
                        break

                    saw_invalid_submission = True
                    return_parts.append(
                        ToolReturnPart(
                            tool_name=call.tool_name,
                            content=receipt,
                            tool_call_id=call.tool_call_id,
                        )
                    )

                if (
                    self._submission.accepted is not None
                    and self._submission.value is not None
                ):
                    if self._capture is not None:
                        # Remove accepted handle from settle map so loop can finish it
                        # after host execution completes.
                        if accepted_tool_call_id is not None:
                            self._capture.calls.pop(
                                (run_id, run_step, accepted_tool_call_id), None
                            )
                        self._capture.settle(
                            run_id, "Closed after single cell accepted."
                        )
                    return self._make_result(
                        code=str(self._submission.value["code"]),
                        accepted_cell=dict(self._submission.accepted),
                        tool_call_id=accepted_tool_call_id,
                        usage=usage,
                        status="completed",
                        accepted_tool_capture=accepted_capture,
                    )

                if saw_invalid_submission:
                    repair_attempts += 1
                    if repair_attempts > _MAX_REPAIR_ATTEMPTS:
                        return self._make_result(
                            code=None,
                            usage=usage,
                            status="invalid_submission",
                            error=(
                                f"python submission failed validation after "
                                f"{_MAX_REPAIR_ATTEMPTS + 1} attempts"
                            ),
                        )
                elif saw_operator_call:
                    operator_steps += 1
                    if operator_steps > _MAX_OPERATOR_STEPS:
                        return self._make_result(
                            code=None,
                            usage=usage,
                            status="invalid_submission",
                            error=(
                                f"operator tool calls exceeded limit "
                                f"({_MAX_OPERATOR_STEPS}) without submitting python code"
                            ),
                        )

                messages.append(response)
                messages.append(ModelRequest(parts=return_parts))
                run_step += 1
        finally:
            if self._capture is not None:
                self._capture.settle(run_id, "Stateless turn ended.")

    def _make_result(
        self,
        *,
        code: str | None,
        usage: _TurnUsage,
        status: str,
        accepted_cell: dict[str, Any] | None = None,
        tool_call_id: str | None = None,
        error: str | None = None,
        retryable: bool = False,
        is_capacity: bool = False,
        metadata: dict[str, Any] | None = None,
        accepted_tool_capture: ToolCallCapture | None = None,
    ) -> BackendTurnResult:
        assistant_text = "\n".join(usage.assistant_texts).strip() or None
        return BackendTurnResult(
            code=code,
            accepted_cell=accepted_cell,
            tool_call_id=tool_call_id,
            input_tokens=usage.input_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            output_tokens=usage.output_tokens,
            reasoning_output_tokens=usage.reasoning_output_tokens,
            requests=usage.requests,
            submission_attempts=tuple(self._submission.attempts),
            operator_tool_calls=tuple(usage.operator_tool_calls),
            status=status,
            error=error,
            retryable=retryable,
            is_capacity=is_capacity,
            assistant_text=assistant_text,
            elapsed_s=round(time.monotonic() - usage.started, 4),
            metadata=dict(metadata) if metadata is not None else {},
            accepted_tool_capture=accepted_tool_capture,
        )
