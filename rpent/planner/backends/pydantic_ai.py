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

"""Async code-submission backend over Pydantic AI / OpenAI-compatible APIs."""

from __future__ import annotations

import asyncio
import contextlib
import math
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from pydantic import TypeAdapter
from pydantic_ai import Agent, RunContext, ToolDefinition
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.toolsets import AbstractToolset, ToolsetTool

from rpent.planner.api_loop import build_model_settings
from rpent.planner.backends.base import BackendResult, CaptureHook
from rpent.planner.base import REASONING_EFFORTS, _wait_for_cleanup
from rpent.planner.context.adapters import request_to_pydantic_ai
from rpent.planner.context.strategy import Request
from rpent.planner.context.types import (
    PYTHON_TOOL_NAME,
    ThinkingPart,
    ToolCallPart,
)
from rpent.planner.gate import (
    DEFAULT_MAX_SUBMISSION_RETRIES,
    PYTHON_TOOL_DESCRIPTION,
    PYTHON_TOOL_SCHEMA,
    _ToolGate,
)
from rpent.planner.retry import (
    DEFAULT_TURN_TIMEOUT_S,
    classify_error,
    is_context_window_error,
    is_response_truncation,
)
from rpent.utils.logging import get_logger

if TYPE_CHECKING:
    from pydantic_ai.models import Model

logger = get_logger("planner.backends.pydantic_ai")

_MAX_REPAIR_ATTEMPTS = DEFAULT_MAX_SUBMISSION_RETRIES
_DICT_ARGS_VALIDATOR = TypeAdapter(dict[str, Any]).validator


def _is_cancel_requested(cancel_requested: Any) -> bool:
    if cancel_requested is None:
        return False
    if callable(cancel_requested):
        return bool(cancel_requested())
    is_set = getattr(cancel_requested, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    return bool(cancel_requested)


@dataclass
class _TurnUsage:
    started: float = field(default_factory=time.monotonic)
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0
    requests: int = 0
    assistant_texts: list[str] = field(default_factory=list)
    thinking_parts: list[ThinkingPart] = field(default_factory=list)
    tool_calls: list[ToolCallPart] = field(default_factory=list)
    last_finish_reason: str | None = None


def _extract_reasoning_tokens(usage: Any) -> int:
    details = usage.details
    if isinstance(details, dict):
        for key in ("reasoning_tokens", "thoughts_tokens", "thinking_tokens"):
            val = details.get(key)
            if isinstance(val, int) and val > 0:
                return val
    return 0


class _ToolGateToolset(AbstractToolset[None]):
    """Pydantic AI toolset routing ``python`` submissions through ``_ToolGate``."""

    def __init__(self, *, gate: _ToolGate, capture: CaptureHook | None = None) -> None:
        self._gate = gate
        self._capture = capture
        self._tool_def = ToolDefinition(
            name=PYTHON_TOOL_NAME,
            description=PYTHON_TOOL_DESCRIPTION,
            parameters_json_schema=PYTHON_TOOL_SCHEMA,
        )
        self._call_seq = 0
        self.end_turn = False
        self.repair_attempts = 0

    @property
    def id(self) -> str | None:
        return "rpent-tool-gate"

    async def get_tools(self, ctx: RunContext[None]) -> dict[str, ToolsetTool[None]]:
        del ctx
        return {
            PYTHON_TOOL_NAME: ToolsetTool(
                toolset=self,
                tool_def=self._tool_def,
                max_retries=DEFAULT_MAX_SUBMISSION_RETRIES,
                args_validator=_DICT_ARGS_VALIDATOR,
            )
        }

    async def call_tool(
        self,
        name: str,
        tool_args: dict[str, Any],
        ctx: RunContext[None],
        tool: ToolsetTool[None],
    ) -> Any:
        del tool
        self._call_seq += 1
        call_id = ctx.tool_call_id or f"call_{self._call_seq}"
        call_part = ToolCallPart(
            call_id=call_id,
            name=name,
            arguments=dict(tool_args) if isinstance(tool_args, Mapping) else {},
        )
        cap_handle = (
            self._capture.get_tool_call(ctx, call_id)
            if self._capture is not None
            else None
        )
        result_part, end_turn = self._gate.handle(call_part)
        content = result_part.content
        accepted = (
            name == PYTHON_TOOL_NAME
            and isinstance(content, dict)
            and bool(content.get("accepted"))
        )

        if self._capture is not None and cap_handle is not None:
            payload = content if isinstance(content, dict) else {"result": content}
            self._capture.feedback(ctx, "rpent.stateless.submission", payload)
            if accepted:
                self._gate.attach_accepted_capture(
                    cap_handle,
                    expected_turn=int(payload["planner_turn"])
                    if isinstance(payload.get("planner_turn"), int)
                    else None,
                )
                self._capture.pop_tool_call(ctx, call_id)
            elif not cap_handle.finished:
                cap_handle.finish("failed", str(payload.get("error") or "rejected"))

        if name == PYTHON_TOOL_NAME and not accepted:
            self.repair_attempts += 1
        if end_turn:
            self.end_turn = True
        return content


class _CaptureCapability(AbstractCapability[None]):
    """Notify the injected ``CaptureHook`` before each model request."""

    def __init__(self, capture: CaptureHook) -> None:
        self._capture = capture

    async def before_model_request(
        self, ctx: RunContext[None], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        self._capture.before_request(ctx)
        return request_context


_GOOGLE_THINKING_BUDGET_MAP: dict[str, int] = {
    "minimal": 128,
    "low": 2048,
    "medium": 8192,
    "high": 24576,
    "xhigh": 24576,
}


def _min_thinking_budget(model: Any, thinking: Any) -> int:
    if not isinstance(thinking, str):
        return 0
    from pydantic_ai.models.anthropic import (
        ANTHROPIC_THINKING_BUDGET_MAP,
        AnthropicModel,
    )
    from pydantic_ai.models.google import GoogleModel

    if isinstance(model, AnthropicModel) and not model.profile.get(
        "anthropic_supports_adaptive_thinking", False
    ):
        return int(ANTHROPIC_THINKING_BUDGET_MAP.get(thinking, 0))
    if isinstance(model, GoogleModel) and not model.profile.get(
        "google_supports_thinking_level", True
    ):
        return _GOOGLE_THINKING_BUDGET_MAP.get(thinking, 0)
    return 0


class PydanticAIBackend:
    """Native async ``PlannerBackend`` over any Pydantic AI ``Model``."""

    transport_name = "api"

    def __init__(
        self,
        *,
        model: Model,
        max_tokens: int = 8192,
        reasoning_effort: str = "none",
        no_images: bool = False,
        timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
        model_settings: Mapping[str, Any] | None = None,
    ) -> None:
        if reasoning_effort not in REASONING_EFFORTS:
            raise ValueError(f"unsupported reasoning effort: {reasoning_effort}")
        if isinstance(max_tokens, bool) or max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        if (
            isinstance(timeout_s, bool)
            or not math.isfinite(timeout_s)
            or timeout_s <= 0
        ):
            raise ValueError("timeout_s must be finite and positive")
        self.model = model
        self.model_name = str(model.model_name or "")
        self.max_tokens = int(max_tokens)
        self.reasoning_effort = reasoning_effort
        self._tool_choice, self._settings = self._resolve_api_settings(model_settings)
        self.no_images = no_images
        self.timeout_s = float(timeout_s)
        self._cancel_event = threading.Event()
        self._active_lock = threading.Lock()
        self._active_loop: asyncio.AbstractEventLoop | None = None
        self._active_task: asyncio.Task[Any] | None = None
        self._closed = False

    @property
    def requires_auto_tool_choice(self) -> bool:
        """Return True when forced tool selection is incompatible with model settings."""
        return self._tool_choice == "auto"

    def extra_stats(self) -> Mapping[str, Any]:
        """Return backend-specific stats (none for Pydantic AI backend)."""
        return {}

    def cancel(self) -> None:
        """Cancel any active turn and mark the backend cancelled."""
        with self._active_lock:
            already_cancelled = self._cancel_event.is_set()
            self._cancel_event.set()
            loop = self._active_loop
            task = self._active_task
        if (
            not already_cancelled
            and loop is not None
            and task is not None
            and not loop.is_closed()
        ):
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    async def aclose(self) -> None:
        """Close the backend and cancel any active turn."""
        with self._active_lock:
            self._closed = True
        self.cancel()

    def _resolve_api_settings(
        self, overrides: Mapping[str, Any] | None = None
    ) -> tuple[Literal["auto", "python"], dict[str, Any]]:
        from pydantic_ai.models.anthropic import AnthropicModel

        base = dict(
            build_model_settings(self.model, self.max_tokens, self.reasoning_effort)
        )
        base["parallel_tool_calls"] = False
        if isinstance(self.model, AnthropicModel):
            base["anthropic_cache_messages"] = False
        thinking = False if self.reasoning_effort == "none" else self.reasoning_effort
        base["thinking"] = thinking
        thinking_budget = _min_thinking_budget(self.model, thinking)
        if thinking_budget > 0 and base["max_tokens"] <= thinking_budget:
            base["max_tokens"] = thinking_budget + self.max_tokens
        # Anthropic rejects forced tool_choice when extended thinking is enabled.
        tool_choice: Literal["auto", "python"] = (
            "auto"
            if isinstance(self.model, AnthropicModel) and thinking is not False
            else "python"
        )
        base["tool_choice"] = [PYTHON_TOOL_NAME] if tool_choice == "python" else "auto"
        if overrides:
            base.update(dict(overrides))
            if "tool_choice" in overrides:
                tc = overrides["tool_choice"]
                tool_choice = "auto" if tc == "auto" else "python"
        return tool_choice, base

    def _resolve_effective_timeout(
        self, timeout_s: float | None, deadline: float | None
    ) -> tuple[float | None, bool]:
        if isinstance(timeout_s, bool):
            raise ValueError("timeout_s must be finite and positive")
        effective = self.timeout_s if timeout_s is None else float(timeout_s)
        if not math.isfinite(effective) or effective <= 0:
            raise ValueError("timeout_s must be finite and positive")
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, True
            effective = min(effective, remaining)
        return effective, False

    async def submit(
        self,
        request: Request,
        *,
        tools: Sequence[Any] = (),
        tool_choice: str | None = None,
        tool_gate: Any | None = None,
        capture: CaptureHook | None = None,
        **kwargs: Any,
    ) -> BackendResult:
        """Execute one planner turn and return a normalized :class:`BackendResult`."""
        del tools
        gate: _ToolGate | None = (
            tool_gate if tool_gate is not None else kwargs.get("gate")
        )
        timeout_s: float | None = kwargs.get("timeout_s")
        deadline: float | None = kwargs.get("deadline")
        cancel_requested = kwargs.get("cancel_requested")

        effective_timeout_s, deadline_expired = self._resolve_effective_timeout(
            timeout_s, deadline
        )
        if deadline_expired:
            return BackendResult(
                error="TimeoutError: API turn deadline already expired",
                is_timeout=True,
                is_transient=True,
                extra_metadata={"status": "error", "elapsed_s": 0.0},
            )
        assert effective_timeout_s is not None

        loop = asyncio.get_running_loop()
        usage = _TurnUsage()
        with self._active_lock:
            if (
                self._cancel_event.is_set()
                or self._closed
                or _is_cancel_requested(cancel_requested)
            ):
                return BackendResult(
                    error="cancelled",
                    is_cancelled=True,
                    extra_metadata={"status": "cancelled", "elapsed_s": 0.0},
                )
            inner_task = asyncio.create_task(
                self._submit_inner(
                    request=request,
                    gate=gate,
                    capture=capture,
                    tool_choice=tool_choice,
                    usage=usage,
                )
            )
            self._active_loop = loop
            self._active_task = inner_task

        result: BackendResult | None = None
        try:
            result = await asyncio.wait_for(inner_task, timeout=effective_timeout_s)
            return result
        except asyncio.CancelledError:
            if not inner_task.done():
                inner_task.cancel()
                with contextlib.suppress(BaseException):
                    await _wait_for_cleanup(inner_task)
            raise
        except (asyncio.TimeoutError, TimeoutError):
            return self._make_result(
                usage=usage,
                status="error",
                accepted_code=None,
                error=f"TimeoutError: API turn timed out after {effective_timeout_s:g}s",
                is_timeout=True,
                is_transient=True,
            )
        finally:
            if gate is not None:
                if (
                    result is None
                    or result.error is not None
                    or result.is_cancelled
                    or gate.accepted_code is None
                ):
                    gate.abort_accepted_capture()
                gate.close()
            with self._active_lock:
                self._active_loop = None
                self._active_task = None

    async def _submit_inner(
        self,
        *,
        request: Request,
        gate: _ToolGate | None,
        capture: CaptureHook | None,
        tool_choice: str | None,
        usage: _TurnUsage,
    ) -> BackendResult:
        from pydantic_ai.messages import (
            TextPart as PydanticTextPart,
        )
        from pydantic_ai.messages import (
            ThinkingPart as PydanticThinkingPart,
        )
        from pydantic_ai.messages import (
            ToolCallPart as PydanticToolCallPart,
        )

        active_model = (
            capture.wrap_model(self.model) if capture is not None else self.model
        )
        user_prompt, message_history = request_to_pydantic_ai(
            request, include_images=not self.no_images
        )
        toolset = (
            _ToolGateToolset(gate=gate, capture=capture) if gate is not None else None
        )
        toolsets: list[AbstractToolset[None]] = [toolset] if toolset is not None else []
        settings = dict(self._settings)
        if tool_choice is not None:
            settings["tool_choice"] = (
                [PYTHON_TOOL_NAME] if tool_choice == PYTHON_TOOL_NAME else tool_choice
            )
        elif gate is None:
            settings.pop("tool_choice", None)

        # Callable model_settings bypasses pydantic-ai's static tool_choice check.
        capabilities: list[AbstractCapability[None]] = (
            [_CaptureCapability(capture)] if capture is not None else []
        )
        agent: Agent[None, str] = Agent(
            model=active_model,
            toolsets=toolsets,
            capabilities=capabilities,
            model_settings=lambda _ctx: settings,
            retries=DEFAULT_MAX_SUBMISSION_RETRIES,
            defer_model_check=True,
        )

        active_run_id: str | None = None
        saw_tool_call = False
        try:
            async with agent.iter(
                user_prompt=user_prompt,
                message_history=message_history,
            ) as run:
                active_run_id = run.run_id
                async for node in run:
                    if Agent.is_model_request_node(node):
                        if toolset is not None and toolset.end_turn:
                            break
                        repair_attempts = toolset.repair_attempts if toolset else 0
                        if (
                            repair_attempts > _MAX_REPAIR_ATTEMPTS
                            or usage.requests >= _MAX_REPAIR_ATTEMPTS + 1
                        ):
                            return self._make_result(
                                usage=usage,
                                status=(
                                    "invalid_submission"
                                    if repair_attempts > 0 or saw_tool_call
                                    else "no_code"
                                ),
                                accepted_code=None,
                                error=(
                                    f"python submission failed validation after "
                                    f"{max(usage.requests, repair_attempts)} attempts"
                                ),
                                extra_metadata=(
                                    {"repair_attempts": repair_attempts}
                                    if repair_attempts
                                    else None
                                ),
                            )
                    elif Agent.is_call_tools_node(node):
                        usage.requests += 1
                        resp = node.model_response
                        if resp.usage is not None:
                            usage.input_tokens += int(resp.usage.input_tokens or 0)
                            usage.cached_input_tokens += int(
                                resp.usage.cache_read_tokens or 0
                            )
                            usage.output_tokens += int(resp.usage.output_tokens or 0)
                            usage.reasoning_output_tokens += _extract_reasoning_tokens(
                                resp.usage
                            )
                        for part in resp.parts:
                            if isinstance(part, PydanticTextPart) and part.content:
                                usage.assistant_texts.append(part.content)
                            elif (
                                isinstance(part, PydanticThinkingPart) and part.content
                            ):
                                usage.thinking_parts.append(
                                    ThinkingPart(text=part.content)
                                )
                            elif isinstance(part, PydanticToolCallPart):
                                saw_tool_call = True
                                raw_args = (
                                    part.args if isinstance(part.args, str) else None
                                )
                                parsed_args: dict[str, Any] = (
                                    dict(part.args)
                                    if isinstance(part.args, Mapping)
                                    else {}
                                )
                                usage.tool_calls.append(
                                    ToolCallPart(
                                        call_id=part.tool_call_id or "",
                                        name=part.tool_name,
                                        arguments=parsed_args,
                                        raw_arguments=raw_args,
                                    )
                                )
                        finish_reason = resp.finish_reason
                        usage.last_finish_reason = finish_reason
                        if finish_reason not in {
                            None,
                            "stop",
                            "tool_call",
                            "tool_calls",
                        }:
                            if finish_reason in {"error", "content_filter"}:
                                return self._make_result(
                                    usage=usage,
                                    status="error",
                                    accepted_code=None,
                                    finish_reason=finish_reason,
                                    error=f"model turn ended with finish_reason={finish_reason!r}",
                                    is_transient=finish_reason == "error",
                                )
                            is_truncated = finish_reason == "length"
                            err_msg = (
                                "model response truncated (finish_reason=length)"
                                if is_truncated
                                else f"unexpected model finish_reason={finish_reason!r}"
                            )
                            return self._make_result(
                                usage=usage,
                                status="no_code",
                                accepted_code=None,
                                finish_reason=finish_reason,
                                no_code_reason=(
                                    "response_truncated"
                                    if is_truncated
                                    else "unexpected_finish_reason"
                                ),
                                error=err_msg,
                            )
                    elif Agent.is_end_node(node):
                        break
        except asyncio.CancelledError:
            raise
        except UnexpectedModelBehavior as exc:
            if is_response_truncation(exc):
                return self._make_result(
                    usage=usage,
                    status="no_code",
                    accepted_code=None,
                    finish_reason="length",
                    no_code_reason="response_truncated",
                    error=f"{type(exc).__name__}: {exc}",
                )
            repair_attempts = toolset.repair_attempts if toolset else 0
            return self._make_result(
                usage=usage,
                status=(
                    "invalid_submission"
                    if repair_attempts > 0 or saw_tool_call
                    else "no_code"
                ),
                accepted_code=None,
                error=f"{type(exc).__name__}: {exc}",
            )
        except Exception as exc:
            if is_context_window_error(exc):
                return self._make_result(
                    usage=usage,
                    status="token_window_exceeded",
                    accepted_code=None,
                    error=f"{type(exc).__name__}: {exc}",
                    is_context_overflow=True,
                )
            return self._make_result(
                usage=usage,
                status="error",
                accepted_code=None,
                error=f"{type(exc).__name__}: {exc}",
                is_transient=classify_error(exc),
            )
        finally:
            if capture is not None and active_run_id is not None:
                capture.settle(active_run_id, "Stateless turn ended.")

        if gate is not None:
            if gate.accepted_code is not None and gate.accepted_cell is not None:
                return self._make_result(
                    usage=usage,
                    status="completed",
                    accepted_code=gate.accepted_code,
                    finish_reason=usage.last_finish_reason,
                )
            if gate.finish_result is not None or (
                toolset is not None and toolset.end_turn
            ):
                return self._make_result(
                    usage=usage,
                    status="completed",
                    accepted_code=None,
                    finish_reason=usage.last_finish_reason,
                )
            return self._make_result(
                usage=usage,
                status="no_code",
                accepted_code=None,
                finish_reason=usage.last_finish_reason,
            )
        return self._make_result(
            usage=usage,
            status="completed",
            accepted_code=None,
            finish_reason=usage.last_finish_reason,
        )

    def _make_result(
        self,
        *,
        usage: _TurnUsage,
        status: str,
        accepted_code: str | None,
        finish_reason: str | None = None,
        no_code_reason: str | None = None,
        error: str | None = None,
        is_timeout: bool = False,
        is_cancelled: bool = False,
        is_transient: bool = False,
        is_context_overflow: bool = False,
        extra_metadata: Mapping[str, Any] | None = None,
    ) -> BackendResult:
        meta: dict[str, Any] = {
            "status": status,
            "elapsed_s": round(time.monotonic() - usage.started, 4),
        }
        if finish_reason is not None:
            meta["finish_reason"] = finish_reason
        if no_code_reason is not None:
            meta["no_code_reason"] = no_code_reason
        if extra_metadata:
            meta.update(dict(extra_metadata))
        reasoning_text = "\n".join(part.text for part in usage.thinking_parts)
        return BackendResult(
            text="\n".join(usage.assistant_texts).strip(),
            tool_calls=tuple(usage.tool_calls),
            finish_reason=finish_reason,
            usage={
                "input_tokens": usage.input_tokens,
                "cached_input_tokens": usage.cached_input_tokens,
                "output_tokens": usage.output_tokens,
                "reasoning_output_tokens": usage.reasoning_output_tokens,
                "requests": usage.requests,
            },
            reasoning_text=reasoning_text,
            thinking_parts=tuple(usage.thinking_parts),
            no_code_reason=no_code_reason,
            accepted_code=accepted_code,
            error=error,
            is_timeout=is_timeout,
            is_cancelled=is_cancelled,
            is_transient=is_transient,
            is_context_overflow=is_context_overflow,
            extra_metadata=meta,
        )


__all__ = ["PydanticAIBackend"]
