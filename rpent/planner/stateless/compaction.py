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

"""Stateless per-turn history-first compaction capability for Pydantic AI."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from pydantic_ai import (
    BinaryContent,
    CallToolsNode,
    ModelRequestNode,
    ModelRetry,
    ModelSettings,
    RunCancelled,
    RunContext,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.capabilities.abstract import (
    AgentNode,
    NodeResult,
    ValidatedToolArgs,
    WrapModelRequestHandler,
    WrapNodeRunHandler,
    WrapToolExecuteHandler,
)
from pydantic_ai.exceptions import UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    SystemPromptPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.result import FinalResult
from pydantic_ai.tools import ToolDefinition
from pydantic_graph import End

from rpent.planner.base import cancel_and_wait
from rpent.planner.model_settings import (
    ModelRequestOverrides,
    apply_model_request_overrides,
)
from rpent.planner.stateless.artifacts import StatelessArtifacts, build_stop_info
from rpent.planner.stateless.history import (
    DEFAULT_MAX_INPUT_TOKENS,
    CellRecord,
    ContextBudgetExceededError,
    HistoryStore,
    estimate_tokens,
    render_history_first_prompt,
)
from rpent.planner.stateless.observation import (
    ObservationCollector,
    ObservationSnapshot,
)
from rpent.planner.stateless.policy_tools import (
    StatelessCodePolicyTools,
    validate_program,
)
from rpent.planner.stateless.retry import (
    AsyncTimeout,
    RetryBudget,
    RetryStats,
    WallBudgetExhaustedError,
    is_capacity_error,
    run_with_transient_retries,
)
from rpent.utils.logging import get_logger

logger = get_logger("stateless")

PYTHON_TOOL_NAME = "python"
_ALLOWED_FINISH_REASONS = frozenset({"tool_call", "tool_calls", "stop", None})
_NO_CODE_RETRY_PROMPT = (
    "No Python cell was executed. Call the python tool to take action "
    "or call robo.finish(status=..., summary=...) inside Python."
)


def _extract_response_text(parts: Sequence[Any]) -> str:
    chunks = [
        part.content.strip()
        for part in parts
        if isinstance(part, TextPart) and part.content.strip()
    ]
    return "\n".join(chunks)


def _extract_plain_text(node: AgentNode[Any], result: End[FinalResult[Any]]) -> str:
    """Extract plain assistant text from an End result or CallToolsNode response."""
    final_result = result.data
    if isinstance(final_result, FinalResult) and isinstance(final_result.output, str):
        text = final_result.output.strip()
        if text:
            return text
    if isinstance(node, CallToolsNode):
        return _extract_response_text(node.model_response.parts)
    return ""


def _extract_cancelled_from_item(item: Any) -> str | None:
    payload: Any = item
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return None
    if isinstance(payload, Mapping) and payload.get("code") == "tool_cancelled":
        detail = payload.get("error") or payload.get("message")
        return str(detail) if detail else "tool execution cancelled"
    return None


def _extract_tool_cancelled_detail(result: NodeResult[Any]) -> str | None:
    """Return cancellation detail if ``result`` contains a ``tool_cancelled`` ToolReturnPart."""
    if not isinstance(result, ModelRequestNode):
        return None
    for part in result.request.parts:
        if not isinstance(part, ToolReturnPart):
            continue
        payload: Any = part.content
        if isinstance(payload, (list, tuple)):
            for item in payload:
                detail = _extract_cancelled_from_item(item)
                if detail is not None:
                    return detail
        else:
            detail = _extract_cancelled_from_item(payload)
            if detail is not None:
                return detail
    return None


def _has_trailing_retry_pair(
    messages: Sequence[ModelMessage],
) -> tuple[ModelResponse, ModelRequest, list[RetryPromptPart]] | None:
    """Return trailing ``(ModelResponse, ModelRequest, retry_parts)`` if present."""
    if len(messages) < 2:
        return None
    last = messages[-1]
    prev = messages[-2]
    if not isinstance(last, ModelRequest) or not isinstance(prev, ModelResponse):
        return None
    retry_parts = [part for part in last.parts if isinstance(part, RetryPromptPart)]
    if not retry_parts:
        return None
    return prev, last, retry_parts


def _format_retry_parts(retry_parts: Sequence[RetryPromptPart]) -> str:
    """Summarize ``RetryPromptPart`` contents into a concise diagnostic string."""
    chunks: list[str] = []
    for part in retry_parts:
        if isinstance(part.content, str):
            text = part.content.strip()
        else:
            text = json.dumps(part.content, ensure_ascii=False, default=str)
        if text:
            chunks.append(text)
    return "; ".join(chunks)


def _estimate_messages_tokens(messages: Sequence[ModelMessage]) -> int:
    """Estimate total tokens for a list of ModelMessages using the stateless estimator."""
    text_chunks: list[str] = []
    image_count = 0
    for msg in messages:
        for part in msg.parts:
            if isinstance(part, SystemPromptPart):
                text_chunks.append(part.content)
            elif isinstance(part, UserPromptPart):
                content = part.content
                if isinstance(content, str):
                    text_chunks.append(content)
                else:
                    for item in content:
                        if isinstance(item, BinaryContent):
                            image_count += 1
                        elif isinstance(item, str):
                            text_chunks.append(item)
                        else:
                            text_chunks.append(str(item))
            elif isinstance(part, ToolCallPart):
                text_chunks.append(part.tool_name)
                if isinstance(part.args, str):
                    text_chunks.append(part.args)
                elif part.args is not None:
                    text_chunks.append(
                        json.dumps(part.args, ensure_ascii=False, default=str)
                    )
            elif isinstance(part, RetryPromptPart):
                if isinstance(part.content, str):
                    text_chunks.append(part.content)
                else:
                    text_chunks.append(
                        json.dumps(part.content, ensure_ascii=False, default=str)
                    )
            else:
                content = getattr(part, "content", None)
                if isinstance(content, str):
                    text_chunks.append(content)
    return estimate_tokens("".join(text_chunks), image_count=image_count)


def format_wall_budget_detail(exc: WallBudgetExhaustedError) -> str:
    """Include underlying backend error text when retry wall budget is exhausted."""
    if exc.retry_blocked and exc.__cause__ is not None:
        cause = exc.__cause__
        cause_str = str(cause).strip()
        cause_text = (
            f"{type(cause).__name__}: {cause_str}"
            if cause_str
            else type(cause).__name__
        )
        if cause_text not in exc.detail:
            return f"{exc.detail} ({cause_text})"
    return exc.detail or str(exc)


_is_capacity_error = is_capacity_error


class StatelessCompaction(AbstractCapability[Any]):
    """Pydantic AI capability for stateless compaction, validation, retry, and artifacts.

    Hooks:
    - ``wrap_node_run``: deterministic turn progression, wall-budget / tool-limit /
      context-window gating, response structure checks, turn artifact persistence,
      and finish/budget short-circuiting.
    - ``wrap_model_request``: in-place single-request transient retry via
      ``run_with_transient_retries`` without restarting ``agent.run()``.
    - ``wrap_tool_execute``: zero-side-effect ``validate_program`` pre-check with
      in-turn ``ModelRetry`` repair and submission artifact persistence.
    - ``before_model_request``: single-copy JSONL history-first prompt replacement
      across turns, while preserving the current turn's broken code +
      ``RetryPromptPart`` tail during in-turn repair.
    """

    def __init__(
        self,
        policy_tools: StatelessCodePolicyTools,
        observation_collector: ObservationCollector,
        task_prompt: str,
        system_prompt: str = "",
        *,
        context_window: int | None = None,
        max_turns: int | None = 120,
        max_no_code_retries: int = 3,
        max_repair_attempts: int = 3,
        model_overrides: ModelRequestOverrides | None = None,
        output_dir: Path | str | None = None,
        history: HistoryStore | None = None,
        retry_budget: RetryBudget | None = None,
        retry_stats: RetryStats | None = None,
        artifacts: StatelessArtifacts | None = None,
        fail_closed: bool = False,
        external_stop_event: Any = None,
    ) -> None:
        if max_turns is not None and max_turns < 1:
            raise ValueError("max_turns must be positive")
        if max_no_code_retries < 0:
            raise ValueError("max_no_code_retries must be non-negative")
        if max_repair_attempts < 0:
            raise ValueError("max_repair_attempts must be non-negative")
        self._policy_tools = policy_tools
        self._observation_collector = observation_collector
        self._task_prompt = task_prompt
        self._system_prompt = system_prompt
        self._context_window = (
            context_window if context_window is not None else DEFAULT_MAX_INPUT_TOKENS
        )
        self._max_turns = max_turns
        self._max_no_code_retries = max_no_code_retries
        self._max_repair_attempts = max_repair_attempts
        self._model_overrides = model_overrides
        self._output_dir = Path(output_dir) if output_dir is not None else None
        self._artifacts = (
            artifacts if artifacts is not None else StatelessArtifacts(self._output_dir)
        )
        self._history = history if history is not None else HistoryStore()
        self._retry_budget = retry_budget
        self._retry_stats = retry_stats
        self._fail_closed = fail_closed
        self._external_stop_event = external_stop_event

        self._turn = 0
        self._turn_started: float | None = None
        self._turn_deadline: float | None = None
        self._no_code_retries = 0
        self._repair_attempts = 0
        self._in_repair = False
        self._tool_execute_handled_retry = False
        self._repair_exhausted_msg: str | None = None
        self._pending_instruction: str | None = None
        self._last_snapshot: ObservationSnapshot | None = None
        self._last_observation_summary = ""
        self._prepared_turn_messages: list[ModelMessage] | None = None
        self._turn_base_messages: list[ModelMessage] | None = None
        self._turn_request_text = ""
        self._turn_image_paths: list[str] = []
        self._turn_submission_attempts: list[dict[str, Any]] = []
        self._abnormal_finish_reasons: list[tuple[int, str]] = []
        self._terminal_stop_reason: str | None = None
        self._terminal_stop_info: dict[str, Any] | None = None
        self._native_finish_result: dict[str, Any] | None = None
        self._last_model_response: ModelResponse | None = None
        self._turn_usage: dict[str, int] = {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_output_tokens": 0,
        }
        self._turn_usage_recorded = False
        self._in_node_retry = False
        self._policy_tools.set_cell_callback(self._on_cell_record)

    @property
    def history(self) -> HistoryStore:
        """Return the in-memory cell and note history store."""
        return self._history

    @property
    def turn(self) -> int:
        """Return the number of model turns prepared so far."""
        return self._turn

    @property
    def abnormal_finish_reasons(self) -> tuple[tuple[int, str], ...]:
        """Return ``(turn, finish_reason)`` pairs observed on abnormal responses."""
        return tuple(self._abnormal_finish_reasons)

    @property
    def terminal_stop_reason(self) -> str | None:
        """Return the deterministic terminal stop reason recorded by the capability."""
        return self._terminal_stop_reason

    @property
    def terminal_stop_info(self) -> dict[str, Any] | None:
        """Return the structured ``stop_info`` dict recorded by the capability."""
        return self._terminal_stop_info

    @property
    def native_finish_result(self) -> dict[str, Any] | None:
        """Return the native task-success payload captured from an observation snapshot."""
        return self._native_finish_result

    @property
    def artifacts(self) -> StatelessArtifacts:
        """Return the stateless artifact writer."""
        return self._artifacts

    @property
    def max_repair_attempts(self) -> int:
        """Return the configured per-turn compile/schema repair limit."""
        return self._max_repair_attempts

    @property
    def turn_deadline(self) -> float | None:
        """Return the monotonic deadline shared across attempts in the current turn."""
        return self._turn_deadline

    @property
    def cells_executed(self) -> int:
        """Return the number of Python cells recorded in history so far."""
        return len(self._history.records)

    def _reset_turn_usage(self) -> None:
        self._turn_usage = {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_output_tokens": 0,
        }
        self._turn_usage_recorded = False

    def _accumulate_response_usage(self, response: ModelResponse) -> None:
        resp_usage = getattr(response, "usage", None)
        if resp_usage is None:
            return
        resp_details = getattr(resp_usage, "details", None)
        self._turn_usage["input_tokens"] += int(
            getattr(resp_usage, "input_tokens", 0) or 0
        )
        self._turn_usage["cached_input_tokens"] += int(
            getattr(resp_usage, "cache_read_tokens", 0) or 0
        )
        self._turn_usage["output_tokens"] += int(
            getattr(resp_usage, "output_tokens", 0) or 0
        )
        self._turn_usage["reasoning_output_tokens"] += int(
            resp_details.get("reasoning_tokens") or 0
            if isinstance(resp_details, Mapping)
            else 0
        )
        self._turn_usage_recorded = True

    def _set_turn_deadline(self) -> None:
        turn_timeout_s = (
            self._retry_budget.turn_timeout_s
            if self._retry_budget is not None
            else None
        )
        self._turn_deadline = (
            time.monotonic() + turn_timeout_s if turn_timeout_s is not None else None
        )

    def _set_turn_clock(self) -> None:
        self._turn_started = time.monotonic()
        self._set_turn_deadline()

    def _effective_retry_budget(self) -> RetryBudget | None:
        if self._retry_budget is None:
            return None
        if self._turn_deadline is None:
            return self._retry_budget
        remaining_turn = self._turn_deadline - time.monotonic()
        if remaining_turn <= 0.0:
            turn_budget = self._retry_budget.turn_timeout_s
            label = f"{turn_budget:g}s" if turn_budget is not None else "turn"
            raise TimeoutError(f"turn {self._turn} timeout budget ({label}) exhausted")
        effective_turn = (
            remaining_turn
            if self._retry_budget.turn_timeout_s is None
            else min(self._retry_budget.turn_timeout_s, remaining_turn)
        )
        return replace(self._retry_budget, turn_timeout_s=effective_turn)

    def _can_retry_request(self) -> bool:
        if self._policy_tools.cells_in_turn != 0:
            return False
        if self._in_repair and self._turn_deadline is not None:
            return time.monotonic() < self._turn_deadline
        return True

    def _terminate_repair_exhausted(
        self, exhausted_msg: str, *, elapsed_s: float | None = None
    ) -> End[FinalResult[Any]]:
        self._in_repair = False
        self._repair_attempts = 0
        self._set_terminal_stop(
            "model_returned_without_code",
            category="error",
            detail=exhausted_msg,
            result_delivery_complete=False,
            allow_new_session=False,
        )
        turn_num = self._turn if self._turn >= 1 else 1
        computed_elapsed = (
            elapsed_s
            if elapsed_s is not None
            else (
                round(time.monotonic() - self._turn_started, 4)
                if self._turn_started is not None
                else 0.0
            )
        )
        self._artifacts.save_turn(
            turn_num,
            {
                "turn": turn_num,
                "request_text": self._turn_request_text,
                "images": list(self._turn_image_paths),
                "submission_attempts": list(self._turn_submission_attempts),
                "cells_in_turn": self._policy_tools.cells_in_turn,
                "stop_reason": "model_returned_without_code",
                "error": exhausted_msg,
                "code": None,
                "elapsed_s": computed_elapsed,
            },
        )
        return End(FinalResult(output=exhausted_msg))

    def close(self) -> None:
        """Detach the cell-record callback from the underlying policy toolkit."""
        self._policy_tools.set_cell_callback(None)

    def _on_cell_record(self, record: CellRecord) -> None:
        """Persist a completed cell record into the deterministic history store."""
        self._history.append_cell(record)

    def _is_execution_uncertain(
        self, snapshot: ObservationSnapshot | None = None
    ) -> bool:
        return bool(
            getattr(self._policy_tools, "execution_uncertain", False)
            or (
                snapshot is not None and getattr(snapshot, "execution_uncertain", False)
            )
        )

    def _set_terminal_stop(
        self,
        reason: str,
        *,
        detail: str | None = None,
        category: str | None = None,
        execution_certain: bool = True,
        result_delivery_complete: bool | None = None,
        cleanup_complete: bool = True,
        allow_new_session: bool | None = None,
        process_interrupted: bool = False,
        error_preceded_cancel: bool = False,
    ) -> None:
        if self._is_execution_uncertain():
            execution_certain = False
        self._terminal_stop_reason = reason
        self._terminal_stop_info = build_stop_info(
            reason=reason,
            category=category,
            detail=detail,
            execution_certain=execution_certain,
            result_delivery_complete=result_delivery_complete,
            cleanup_complete=cleanup_complete,
            allow_new_session=allow_new_session,
            process_interrupted=process_interrupted,
            error_preceded_cancel=error_preceded_cancel,
        )

    def _record_finish_result_stop(self, finish_result: Any) -> None:
        raw_reason = (
            finish_result.get("stop_reason")
            if isinstance(finish_result, dict)
            else None
        )
        stop_reason = (
            str(raw_reason).strip()
            if isinstance(raw_reason, str) and raw_reason.strip()
            else "finish"
        )
        raw_detail = (
            finish_result.get("error") or finish_result.get("summary")
            if isinstance(finish_result, dict)
            else None
        )
        detail = str(raw_detail) if raw_detail else None
        if stop_reason == "execution_state_unknown":
            unknown_detail = (
                detail
                or "robot execution state is unknown after finish/cell termination"
            )
            self._set_terminal_stop(
                stop_reason,
                category="error",
                detail=unknown_detail,
                execution_certain=False,
                result_delivery_complete=False,
                allow_new_session=False,
                error_preceded_cancel=True,
            )
        else:
            self._set_terminal_stop(stop_reason, detail=detail)

    def _save_early_stop_turn(
        self,
        *,
        stop_reason: str,
        error: str | None = None,
        turn: int | None = None,
        include_turn_context: bool = False,
    ) -> None:
        turn_num = self._turn if turn is None else turn
        if turn_num < 1:
            turn_num = 1
        elapsed_s = (
            round(time.monotonic() - self._turn_started, 4)
            if self._turn_started is not None
            else 0.0
        )
        payload: dict[str, Any] = {
            "turn": turn_num,
            "stop_reason": stop_reason,
            "error": error,
            "code": None,
            "elapsed_s": elapsed_s,
        }
        if include_turn_context:
            payload.update(
                {
                    "request_text": self._turn_request_text,
                    "images": list(self._turn_image_paths),
                    "submission_attempts": list(self._turn_submission_attempts),
                    "cells_in_turn": 0,
                }
            )
        self._artifacts.save_turn(turn_num, payload)

    async def _terminate_wall_budget_timeout(
        self,
        *,
        phase: str,
        cancel_active: bool = False,
    ) -> End[FinalResult[Any]]:
        cleanup_complete = True
        if cancel_active:
            cancel_fn = getattr(self._policy_tools, "cancel_active_and_wait", None)
            if callable(cancel_fn):
                try:
                    drained = await cancel_and_wait(cancel_fn)
                    if drained is False:
                        cleanup_complete = False
                except Exception as exc:
                    cleanup_complete = False
                    logger.warning(
                        "policy_tools.cancel_active_and_wait() failed during wall timeout: %s",
                        exc,
                    )
        if cancel_active and not cleanup_complete:
            mark_unreaped = getattr(self._policy_tools, "mark_worker_unreaped", None)
            if callable(mark_unreaped):
                mark_unreaped()
        wall_s = (
            self._retry_budget.wall_timeout_s
            if self._retry_budget is not None
            else None
        )
        budget_label = f" {wall_s:g}s" if wall_s is not None else ""
        detail = (
            f"episode wall budget{budget_label} exhausted during turn {self._turn} "
            f"{phase}"
        )
        self._set_terminal_stop(
            "wall_budget_exhausted",
            category="timeout",
            detail=detail,
            execution_certain=not (cancel_active and not cleanup_complete),
            cleanup_complete=cleanup_complete,
        )
        self._save_early_stop_turn(
            stop_reason="wall_budget_exhausted",
            error=detail,
        )
        return End(FinalResult(output=detail))

    def _tool_limit_reached(self) -> bool:
        if self._max_turns is None:
            return False
        return (
            self._policy_tools.tool_calls_used >= self._max_turns
            or len(self._history.records) >= self._max_turns
        )

    def _render_turn_messages(
        self,
        snapshot: ObservationSnapshot,
        *,
        extra_instruction: str | None = None,
    ) -> tuple[list[ModelMessage], str]:
        display_max_turns = self._max_turns if self._max_turns is not None else 120
        execution_limits = {
            **self._policy_tools.execution_limits,
            "max_cells": display_max_turns,
        }
        prompt_text = render_history_first_prompt(
            task_prompt=self._task_prompt,
            history=self._history,
            observation=snapshot,
            turn=self._turn,
            max_turns=display_max_turns,
            namespace_epoch=self._policy_tools.namespace_epoch,
            execution_limits=execution_limits,
            context_window=self._context_window,
            system_prompt=self._system_prompt,
            extra_instruction=extra_instruction,
            fail_closed=self._fail_closed,
        )
        user_parts: list[Any] = [prompt_text]
        for img in snapshot.images:
            if img.label:
                user_parts.append(img.label)
            img_bytes = img.data if hasattr(img, "data") else img.image_bytes
            user_parts.append(BinaryContent(data=img_bytes, media_type=img.media_type))
        messages: list[ModelMessage] = [
            ModelRequest(
                parts=[
                    SystemPromptPart(content=self._system_prompt),
                    UserPromptPart(content=user_parts),
                ]
            )
        ]
        return messages, prompt_text

    def _apply_model_overrides(self, request_context: ModelRequestContext) -> None:
        overrides = self._model_overrides
        settings = apply_model_request_overrides(
            request_context.model_settings or {},
            overrides,
        )
        if overrides is None or overrides.parallel_tool_calls is None:
            settings["parallel_tool_calls"] = False

        allow_text_output = overrides is not None and overrides.tool_choice == "auto"
        settings["tool_choice"] = "auto" if allow_text_output else [PYTHON_TOOL_NAME]
        request_context.model_settings = cast(ModelSettings, settings)

        params = getattr(request_context, "model_request_parameters", None)
        if params is not None:
            request_context.model_request_parameters = replace(
                params, allow_text_output=allow_text_output
            )

    async def before_model_request(
        self,
        ctx: RunContext[Any],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        """Replace message history with a single-copy prompt or preserve repair tail."""
        del ctx
        if not self._in_repair and self._turn_base_messages is not None:
            trailing = _has_trailing_retry_pair(request_context.messages)
            if trailing is not None:
                _, _, retry_parts = trailing
                err_detail = (
                    _format_retry_parts(retry_parts)
                    or "tool argument validation failed"
                )
                self._turn_submission_attempts.append(
                    {
                        "attempt": len(self._turn_submission_attempts) + 1,
                        "accepted": False,
                        "error": err_detail,
                        "tool_call_id": getattr(retry_parts[0], "tool_call_id", None),
                    }
                )
                if self._repair_attempts < self._max_repair_attempts:
                    self._repair_attempts += 1
                    self._in_repair = True
                else:
                    exhausted_msg = (
                        f"model did not submit valid source after "
                        f"{self._max_repair_attempts} repair attempt(s): {err_detail}"
                    )
                    self._history.append_note(self._turn, exhausted_msg)
                    self._terminate_repair_exhausted(exhausted_msg)
                    raise UnexpectedModelBehavior(exhausted_msg)

        if self._in_repair and self._turn_base_messages is not None:
            repair_pairs: list[ModelMessage] = []
            idx = len(request_context.messages) - 1
            while idx >= 1:
                msg = request_context.messages[idx]
                prev = request_context.messages[idx - 1]
                if (
                    isinstance(msg, ModelRequest)
                    and any(isinstance(part, RetryPromptPart) for part in msg.parts)
                    and isinstance(prev, ModelResponse)
                ):
                    repair_pairs.append(msg)
                    repair_pairs.append(prev)
                    idx -= 2
                    continue
                if repair_pairs:
                    break
                idx -= 1
            if repair_pairs:
                repair_pairs.reverse()
                request_context.messages = [*self._turn_base_messages, *repair_pairs]
            else:
                tail_start: int | None = None
                for i in range(len(request_context.messages) - 1, -1, -1):
                    if isinstance(request_context.messages[i], ModelResponse):
                        tail_start = i
                        break
                if tail_start is not None:
                    repair_tail = list(request_context.messages[tail_start:])
                    request_context.messages = [
                        *self._turn_base_messages,
                        *repair_tail,
                    ]
                else:
                    request_context.messages = list(self._turn_base_messages)
            estimated = _estimate_messages_tokens(request_context.messages)
            if estimated > self._context_window:
                raise ContextBudgetExceededError(
                    estimated_tokens=estimated,
                    limit=self._context_window,
                )
            self._apply_model_overrides(request_context)
            return request_context

        if self._prepared_turn_messages is not None:
            messages = self._prepared_turn_messages
            self._prepared_turn_messages = None
            request_context.messages = list(messages)
            self._apply_model_overrides(request_context)
            return request_context

        # Fallback path when before_model_request is invoked directly without wrap_node_run.
        self._turn += 1
        self._set_turn_clock()
        self._reset_turn_usage()
        self._repair_attempts = 0
        self._in_repair = False
        self._repair_exhausted_msg = None
        self._turn_submission_attempts = []
        self._policy_tools.begin_turn(self._turn)
        snapshot = await asyncio.to_thread(self._observation_collector.collect)
        self._last_snapshot = snapshot
        self._last_observation_summary = snapshot.summary
        saved_imgs = self._artifacts.save_input_images(self._turn, snapshot.images)
        self._turn_image_paths = [str(path) for path in saved_imgs]

        extra_instruction = self._pending_instruction
        self._pending_instruction = None
        messages, prompt_text = self._render_turn_messages(
            snapshot, extra_instruction=extra_instruction
        )
        self._turn_request_text = prompt_text
        self._turn_base_messages = messages
        request_context.messages = list(messages)
        self._apply_model_overrides(request_context)
        return request_context

    async def after_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        response: ModelResponse,
    ) -> ModelResponse:
        """Record the latest model response for finish_reason checks on End results."""
        del ctx, request_context
        self._last_model_response = response
        self._accumulate_response_usage(response)
        return response

    async def wrap_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        """Retry transient single-request failures in-place when not already node-wrapped."""
        del ctx
        if self._retry_budget is None or self._in_node_retry:
            return await handler(request_context)
        budget = self._effective_retry_budget()
        assert budget is not None
        return await run_with_transient_retries(
            lambda _attempt_timeout_s: handler(request_context),
            budget=budget,
            stats=self._retry_stats,
            turn=self._turn,
            can_retry=self._can_retry_request,
            is_capacity_error=_is_capacity_error,
            has_executed_cells=lambda: len(self._history.records) > 0,
        )

    async def wrap_tool_execute(
        self,
        ctx: RunContext[Any],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: ValidatedToolArgs,
        handler: WrapToolExecuteHandler,
    ) -> Any:
        """Validate ``python`` submissions with zero side effects before execution."""
        del ctx, tool_def
        if call.tool_name != PYTHON_TOOL_NAME:
            return await handler(args)

        try:
            code = validate_program(args)
        except (ValueError, TypeError, SyntaxError) as exc:
            err_detail = f"{type(exc).__name__}: {exc}"
            self._turn_submission_attempts.append(
                {
                    "attempt": len(self._turn_submission_attempts) + 1,
                    "accepted": False,
                    "error": err_detail,
                    "tool_call_id": call.tool_call_id,
                }
            )
            if self._repair_attempts < self._max_repair_attempts:
                self._repair_attempts += 1
                self._in_repair = True
                self._tool_execute_handled_retry = True
                raise ModelRetry(
                    f"Python submission rejected before execution ({err_detail}). "
                    "No cell was executed and no budget was consumed. Fix the code "
                    f"and call python(code=...) again (repair attempt "
                    f"{self._repair_attempts}/{self._max_repair_attempts})."
                ) from exc
            self._repair_attempts = 0
            self._in_repair = False
            exhausted_msg = (
                f"model did not submit valid source after "
                f"{self._max_repair_attempts} repair attempt(s): {err_detail}"
            )
            self._history.append_note(self._turn, exhausted_msg)
            self._repair_exhausted_msg = exhausted_msg
            return json.dumps({"error": exhausted_msg, "code": "validation_exhausted"})

        self._repair_attempts = 0
        self._in_repair = False
        self._turn_submission_attempts.append(
            {
                "attempt": len(self._turn_submission_attempts) + 1,
                "accepted": True,
                "error": None,
                "tool_call_id": call.tool_call_id,
            }
        )
        next_cell_index = len(self._history.records) + 1
        self._artifacts.save_submission(
            turn=self._turn,
            code=code,
            arguments=args,
            cell_id=f"cell_{next_cell_index:06d}",
            tool_call_id=call.tool_call_id,
        )
        return await handler(args)

    def _save_no_code_retry_turn(
        self,
        *,
        retry_reason: str,
        hint: str,
        finish_reason: str | None = None,
    ) -> None:
        if self._artifacts is None or self._turn < 1:
            return
        elapsed_s = (
            round(time.monotonic() - self._turn_started, 4)
            if self._turn_started is not None
            else 0.0
        )
        payload: dict[str, Any] = {
            "turn": self._turn,
            "request_text": self._turn_request_text,
            "images": list(self._turn_image_paths),
            "submission_attempts": list(self._turn_submission_attempts),
            "cells_in_turn": 0,
            "retry_reason": retry_reason,
            "no_code_retry": self._no_code_retries,
            "hint": hint,
            "code": None,
            "elapsed_s": elapsed_s,
        }
        if finish_reason is not None:
            payload["finish_reason"] = finish_reason
        self._artifacts.save_turn(self._turn, payload)

    def _retry_or_end_no_code(
        self,
        *,
        hint: str,
        fallback_output: str,
        protocol_violation: bool = False,
    ) -> NodeResult[Any]:
        self._in_repair = False
        self._repair_attempts = 0
        if self._no_code_retries < self._max_no_code_retries:
            self._no_code_retries += 1
            self._pending_instruction = hint
            self._save_no_code_retry_turn(
                retry_reason="invalid_tool_call" if protocol_violation else "no_code",
                hint=hint,
            )
            return ModelRequestNode(
                request=ModelRequest(parts=[UserPromptPart(content=hint)])
            )
        if protocol_violation:
            self._set_terminal_stop(
                "model_returned_without_code",
                category="error",
                detail=fallback_output,
                result_delivery_complete=False,
                allow_new_session=False,
            )
            self._save_early_stop_turn(
                stop_reason="model_returned_without_code",
                error=fallback_output,
                include_turn_context=True,
            )
            return End(FinalResult(output=fallback_output))
        self._set_terminal_stop("model_output", detail=fallback_output)
        self._save_early_stop_turn(
            stop_reason="model_output",
            error=None,
            include_turn_context=True,
        )
        return End(FinalResult(output=fallback_output))

    def _handle_abnormal_finish_reason(
        self, response: ModelResponse
    ) -> NodeResult[Any] | None:
        finish_reason = getattr(response, "finish_reason", None)
        if finish_reason in _ALLOWED_FINISH_REASONS:
            return None
        reason_str = str(finish_reason)
        self._abnormal_finish_reasons.append((self._turn, reason_str))
        is_truncated = finish_reason == "length"
        err_msg = (
            "model response truncated (finish_reason=length)"
            if is_truncated
            else f"unexpected model finish_reason={finish_reason!r}"
        )
        logger.warning("Stateless turn %d: %s", self._turn, err_msg)
        text = _extract_response_text(response.parts)
        if text:
            self._history.append_note(self._turn, text)
        if self._no_code_retries < self._max_no_code_retries:
            self._no_code_retries += 1
            self._in_repair = False
            self._repair_attempts = 0
            hint = (
                f"Previous response ended abnormally ({err_msg}). "
                "No tool call was executed. Call the python tool with a "
                "complete, concise Python cell."
            )
            self._pending_instruction = hint
            self._save_no_code_retry_turn(
                retry_reason="abnormal_finish_reason",
                hint=hint,
                finish_reason=reason_str,
            )
            return ModelRequestNode(
                request=ModelRequest(parts=[UserPromptPart(content=hint)])
            )
        if is_truncated:
            trunc_msg = (
                "Model exceeded token limit before any response was generated "
                "(finish_reason=length)"
            )
            self._save_early_stop_turn(
                stop_reason="response_truncated",
                error=trunc_msg,
            )
            raise UnexpectedModelBehavior(trunc_msg)
        self._save_early_stop_turn(
            stop_reason="planner_error",
            error=err_msg,
        )
        raise UnexpectedModelBehavior(err_msg)

    def _validate_model_response_node(
        self, result: CallToolsNode[Any, Any]
    ) -> NodeResult[Any]:
        response = result.model_response
        abnormal = self._handle_abnormal_finish_reason(response)
        if abnormal is not None:
            return abnormal

        tool_calls = [part for part in response.parts if isinstance(part, ToolCallPart)]
        if len(tool_calls) != 1 or tool_calls[0].tool_name != PYTHON_TOOL_NAME:
            text = _extract_response_text(response.parts)
            if text:
                self._history.append_note(self._turn, text)
            if not tool_calls:
                return self._retry_or_end_no_code(
                    hint=_NO_CODE_RETRY_PROMPT,
                    fallback_output=text or _NO_CODE_RETRY_PROMPT,
                    protocol_violation=False,
                )
            names = [call.tool_name for call in tool_calls]
            err_msg = (
                f"Expected exactly one '{PYTHON_TOOL_NAME}' tool call per turn, "
                f"got {names}. No action was executed. Call the python tool "
                "exactly once."
            )
            return self._retry_or_end_no_code(
                hint=err_msg,
                fallback_output=err_msg,
                protocol_violation=True,
            )

        # Single `python` tool call: hand off to CallToolsNode so wrap_tool_execute
        # performs zero-side-effect validation and in-turn ModelRetry repair.
        return result

    async def _run_model_request_node(
        self,
        ctx: RunContext[Any],
        node: ModelRequestNode[Any, Any],
        handler: WrapNodeRunHandler[Any],
    ) -> NodeResult[Any]:
        if self._retry_budget is None:
            return await handler(node)

        first_attempt = True
        history = getattr(ctx, "messages", None)
        if not isinstance(history, list):
            ctx_state = getattr(ctx, "state", None)
            history = getattr(ctx_state, "message_history", None)
        history_len = len(history) if isinstance(history, list) else None

        async def _attempt(_attempt_timeout_s: float | None) -> NodeResult[Any]:
            nonlocal first_attempt
            if first_attempt:
                first_attempt = False
                return await handler(node)
            if isinstance(history, list) and history_len is not None:
                del history[history_len:]
            if not self._in_repair:
                self._set_turn_deadline()
                if self._turn_base_messages is not None:
                    self._prepared_turn_messages = self._turn_base_messages
            return await handler(ModelRequestNode(request=node.request))

        budget = self._effective_retry_budget()
        assert budget is not None
        self._in_node_retry = True
        try:
            return await run_with_transient_retries(
                _attempt,
                budget=budget,
                stats=self._retry_stats,
                turn=self._turn,
                can_retry=self._can_retry_request,
                is_capacity_error=_is_capacity_error,
                has_executed_cells=lambda: len(self._history.records) > 0,
                max_backoff_deadline_s=self._turn_deadline if self._in_repair else None,
                cancel_exceptions=(RunCancelled,),
            )
        finally:
            self._in_node_retry = False

    async def wrap_node_run(
        self,
        ctx: RunContext[Any],
        *,
        node: AgentNode[Any],
        handler: WrapNodeRunHandler[Any],
    ) -> NodeResult[Any]:
        """Enforce deterministic turn gating, response checks, artifacts, and stops."""
        if isinstance(node, ModelRequestNode) and not self._in_repair:
            if self._retry_budget is not None:
                _, wall_detail = self._retry_budget.compute_attempt_timeout_s(
                    turn=self._turn + 1, attempt_index=1
                )
                if wall_detail is not None:
                    self._set_turn_clock()
                    self._set_terminal_stop(
                        "wall_budget_exhausted",
                        category="timeout",
                        detail=wall_detail,
                    )
                    self._save_early_stop_turn(
                        stop_reason="wall_budget_exhausted",
                        error=wall_detail,
                        turn=self._turn + 1,
                    )
                    return End(FinalResult(output=wall_detail))

            if self._tool_limit_reached():
                detail = f"Tool call limit reached ({self._max_turns})"
                self._set_terminal_stop("tool_limit", detail=detail)
                return End(FinalResult(output="Tool call limit reached"))

            self._turn += 1
            self._turn_started = time.monotonic()
            self._turn_deadline = None
            self._reset_turn_usage()
            self._repair_attempts = 0
            self._in_repair = False
            self._repair_exhausted_msg = None
            self._turn_submission_attempts = []
            self._turn_request_text = ""
            self._turn_image_paths = []
            self._policy_tools.begin_turn(self._turn)
            try:
                if (
                    self._retry_budget is not None
                    and self._retry_budget.wall_timeout_s is not None
                ):
                    remaining_wall = self._retry_budget.remaining_wall_s()
                    if remaining_wall is not None and remaining_wall <= 0.0:
                        return await self._terminate_wall_budget_timeout(
                            phase="observation", cancel_active=False
                        )
                    obs_wall_cm = AsyncTimeout(remaining_wall)
                    try:
                        async with obs_wall_cm:
                            snapshot = await asyncio.to_thread(
                                self._observation_collector.collect
                            )
                    except (asyncio.TimeoutError, TimeoutError):
                        if not obs_wall_cm.expired():
                            raise
                        if self._retry_budget.is_stopped():
                            raise asyncio.CancelledError from None
                        return await self._terminate_wall_budget_timeout(
                            phase="observation", cancel_active=True
                        )
                else:
                    snapshot = await asyncio.to_thread(
                        self._observation_collector.collect
                    )
            except (asyncio.CancelledError, RunCancelled):
                self._save_early_stop_turn(
                    stop_reason="cancelled",
                    error=None,
                )
                raise
            except Exception as exc:
                if self._terminal_stop_reason is None:
                    self._save_early_stop_turn(
                        stop_reason="planner_error",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                raise
            self._last_snapshot = snapshot
            self._last_observation_summary = snapshot.summary
            if getattr(snapshot, "cancelled", False):
                cancel_detail = (
                    getattr(snapshot, "error", None) or "observation cancelled"
                )
                execution_uncertain = self._is_execution_uncertain(snapshot)
                self._set_terminal_stop(
                    "cancelled",
                    category="cancelled",
                    detail=str(cancel_detail),
                    execution_certain=not execution_uncertain,
                    process_interrupted=True,
                    allow_new_session=False,
                )
                self._save_early_stop_turn(
                    stop_reason="cancelled",
                    error=None,
                )
                return End(FinalResult(output=cancel_detail))
            native_finish = getattr(snapshot, "native_finish", None)
            if native_finish is not None:
                self._native_finish_result = native_finish
                native_reason = (
                    getattr(snapshot, "native_stop_reason", None)
                    or "native_task_success"
                )
                detail = (
                    str(native_finish.get("summary"))
                    if isinstance(native_finish, dict) and native_finish.get("summary")
                    else None
                )
                execution_uncertain = self._is_execution_uncertain(snapshot)
                if native_reason == "execution_state_unknown":
                    self._set_terminal_stop(
                        native_reason,
                        detail=detail,
                        execution_certain=False,
                        error_preceded_cancel=True,
                        allow_new_session=False,
                    )
                else:
                    self._set_terminal_stop(
                        native_reason,
                        detail=detail,
                        execution_certain=not execution_uncertain,
                    )
                self._save_early_stop_turn(
                    stop_reason=native_reason,
                    error=detail
                    if native_reason == "execution_state_unknown"
                    else None,
                )
                return End(FinalResult(output=native_finish))
            if getattr(snapshot, "is_error", False):
                err_detail = getattr(snapshot, "error", None) or "observation failed"
                execution_uncertain = self._is_execution_uncertain(snapshot)
                self._set_terminal_stop(
                    "host_error",
                    detail=str(err_detail),
                    execution_certain=not execution_uncertain,
                )
                self._save_early_stop_turn(
                    stop_reason="host_error",
                    error=str(err_detail),
                )
                return End(FinalResult(output=err_detail))
            saved_imgs = self._artifacts.save_input_images(self._turn, snapshot.images)
            self._turn_image_paths = [str(path) for path in saved_imgs]

            extra_instruction = self._pending_instruction
            self._pending_instruction = None
            try:
                messages, prompt_text = self._render_turn_messages(
                    snapshot, extra_instruction=extra_instruction
                )
            except ContextBudgetExceededError as exc:
                detail = str(exc)
                self._set_terminal_stop("token_window_exceeded", detail=detail)
                self._save_early_stop_turn(
                    stop_reason="token_window_exceeded",
                    error=detail,
                )
                return End(FinalResult(output=detail))
            self._turn_request_text = prompt_text
            self._prepared_turn_messages = messages
            self._turn_base_messages = messages
            self._set_turn_deadline()

        try:
            if isinstance(node, ModelRequestNode):
                self._last_model_response = None
                result = await self._run_model_request_node(ctx, node, handler)
            elif isinstance(node, CallToolsNode):
                self._tool_execute_handled_retry = False
                if (
                    self._retry_budget is not None
                    and self._retry_budget.wall_timeout_s is not None
                ):
                    remaining_wall = self._retry_budget.remaining_wall_s()
                    if remaining_wall is not None and remaining_wall <= 0.0:
                        return await self._terminate_wall_budget_timeout(
                            phase="tool execution", cancel_active=False
                        )
                    tool_wall_cm = AsyncTimeout(remaining_wall)
                    try:
                        async with tool_wall_cm:
                            result = await handler(node)
                    except (asyncio.TimeoutError, TimeoutError):
                        if not tool_wall_cm.expired():
                            raise
                        if (
                            self._external_stop_event is not None
                            and self._external_stop_event.is_set()
                        ):
                            raise asyncio.CancelledError from None
                        return await self._terminate_wall_budget_timeout(
                            phase="tool execution", cancel_active=True
                        )
                else:
                    result = await handler(node)
            else:
                result = await handler(node)
        except (asyncio.CancelledError, RunCancelled):
            if isinstance(node, (ModelRequestNode, CallToolsNode)) and self._turn > 0:
                self._save_early_stop_turn(
                    stop_reason="cancelled",
                    error=None,
                )
            raise
        except WallBudgetExhaustedError as exc:
            reason = exc.stop_reason
            detail = format_wall_budget_detail(exc)
            if exc.retry_blocked:
                self._set_terminal_stop(
                    reason,
                    category="error",
                    detail=detail,
                    result_delivery_complete=False,
                    allow_new_session=False,
                    error_preceded_cancel=True,
                )
            else:
                self._set_terminal_stop(
                    reason,
                    category="timeout",
                    detail=detail,
                )
            self._save_early_stop_turn(
                stop_reason=reason,
                error=detail,
            )
            return End(FinalResult(output=detail))
        except ContextBudgetExceededError as exc:
            detail = str(exc)
            self._in_repair = False
            self._repair_attempts = 0
            self._set_terminal_stop("token_window_exceeded", detail=detail)
            self._save_early_stop_turn(
                stop_reason="token_window_exceeded",
                error=detail,
            )
            return End(FinalResult(output=detail))
        except Exception as exc:
            if (
                isinstance(node, ModelRequestNode)
                and self._turn > 0
                and self._terminal_stop_reason is None
            ):
                if isinstance(exc, UsageLimitExceeded):
                    early_reason = "request_limit"
                elif (
                    isinstance(exc, UnexpectedModelBehavior)
                    and "token limit" in str(exc).lower()
                    and "before any response was generated" in str(exc).lower()
                ):
                    early_reason = "response_truncated"
                else:
                    early_reason = "planner_error"
                self._save_early_stop_turn(
                    stop_reason=early_reason,
                    error=f"{type(exc).__name__}: {exc}",
                )
            raise

        if isinstance(node, ModelRequestNode) and isinstance(result, CallToolsNode):
            return self._validate_model_response_node(result)

        if isinstance(node, CallToolsNode):
            elapsed_s = (
                round(time.monotonic() - self._turn_started, 4)
                if self._turn_started is not None
                else 0.0
            )
            last_record = self._policy_tools.last_cell_record
            cell_interrupted = (
                last_record is not None
                and last_record.stop_reason == "interrupted"
                and last_record.stop_source != "internal"
            )
            tool_cancelled_detail = (
                None if cell_interrupted else _extract_tool_cancelled_detail(result)
            )
            host_error = (
                self._policy_tools.finish_result is None
                and last_record is not None
                and last_record.stop_reason == "error"
            )
            if self._repair_exhausted_msg is not None:
                exhausted_msg = self._repair_exhausted_msg
                self._repair_exhausted_msg = None
                return self._terminate_repair_exhausted(
                    exhausted_msg, elapsed_s=elapsed_s
                )
            if (
                isinstance(result, ModelRequestNode)
                and not self._tool_execute_handled_retry
                and self._policy_tools.cells_in_turn == 0
            ):
                retry_parts = [
                    part
                    for part in result.request.parts
                    if isinstance(part, RetryPromptPart)
                ]
                if retry_parts:
                    err_detail = (
                        _format_retry_parts(retry_parts)
                        or "tool argument validation failed"
                    )
                    self._turn_submission_attempts.append(
                        {
                            "attempt": len(self._turn_submission_attempts) + 1,
                            "accepted": False,
                            "error": err_detail,
                            "tool_call_id": getattr(
                                retry_parts[0], "tool_call_id", None
                            ),
                        }
                    )
                    if self._repair_attempts < self._max_repair_attempts:
                        self._repair_attempts += 1
                        self._in_repair = True
                        self._artifacts.save_turn(
                            self._turn,
                            {
                                "turn": self._turn,
                                "request_text": self._turn_request_text,
                                "images": list(self._turn_image_paths),
                                "submission_attempts": list(
                                    self._turn_submission_attempts
                                ),
                                "cells_in_turn": self._policy_tools.cells_in_turn,
                                "elapsed_s": elapsed_s,
                            },
                        )
                        return result
                    exhausted_msg = (
                        f"model did not submit valid source after "
                        f"{self._max_repair_attempts} repair attempt(s): {err_detail}"
                    )
                    self._history.append_note(self._turn, exhausted_msg)
                    return self._terminate_repair_exhausted(
                        exhausted_msg, elapsed_s=elapsed_s
                    )
            if self._turn_usage_recorded:
                turn_usage = dict(self._turn_usage)
            else:
                resp_usage = getattr(self._last_model_response, "usage", None)
                resp_details = getattr(resp_usage, "details", None)
                turn_usage = {
                    "input_tokens": int(getattr(resp_usage, "input_tokens", 0) or 0),
                    "cached_input_tokens": int(
                        getattr(resp_usage, "cache_read_tokens", 0) or 0
                    ),
                    "output_tokens": int(getattr(resp_usage, "output_tokens", 0) or 0),
                    "reasoning_output_tokens": int(
                        resp_details.get("reasoning_tokens") or 0
                        if isinstance(resp_details, Mapping)
                        else 0
                    ),
                }
            turn_payload: dict[str, Any] = {
                "turn": self._turn,
                "request_text": self._turn_request_text,
                "images": list(self._turn_image_paths),
                "submission_attempts": list(self._turn_submission_attempts),
                "usage": turn_usage,
                "cells_in_turn": self._policy_tools.cells_in_turn,
                "elapsed_s": elapsed_s,
            }
            if last_record is not None:
                turn_payload["code"] = last_record.code
                turn_payload["execution"] = {
                    "cell_id": last_record.cell_id,
                    "stop_reason": last_record.stop_reason,
                    "calls_count": len(last_record.calls),
                    "elapsed_s": last_record.elapsed_s,
                    "error": last_record.error,
                    "finished": last_record.finished,
                    "namespace_reset": bool(last_record.namespace_reset),
                    "interrupted": last_record.stop_reason == "interrupted",
                    "timed_out": last_record.stop_reason == "timed_out",
                }
            if host_error:
                assert last_record is not None
                turn_payload["stop_reason"] = "host_error"
                turn_payload["error"] = last_record.error
            elif cell_interrupted or tool_cancelled_detail is not None:
                turn_payload["stop_reason"] = "cancelled"
            self._artifacts.save_turn(self._turn, turn_payload)
            if self._policy_tools.cells_in_turn > 0:
                self._no_code_retries = 0
                self._repair_attempts = 0
                self._in_repair = False
            if host_error:
                assert last_record is not None
                detail = last_record.error or "python tool execution failed"
                self._set_terminal_stop(
                    "host_error",
                    detail=detail,
                    execution_certain=not self._is_execution_uncertain(),
                    error_preceded_cancel=True,
                    allow_new_session=False,
                )
                return End(FinalResult(output=detail))
            if cell_interrupted or tool_cancelled_detail is not None:
                cancel_detail = (
                    (
                        last_record.error
                        if last_record is not None and last_record.error
                        else None
                    )
                    if cell_interrupted
                    else tool_cancelled_detail
                ) or "cell execution interrupted"
                self._native_finish_result = None
                self._set_terminal_stop(
                    "cancelled",
                    category="cancelled",
                    detail=cancel_detail,
                    execution_certain=not self._is_execution_uncertain(),
                    process_interrupted=True,
                    allow_new_session=False,
                )
                return End(FinalResult(output=cancel_detail))
            if self._policy_tools.finish_result is not None:
                self._record_finish_result_stop(self._policy_tools.finish_result)
                return End(FinalResult(output=self._policy_tools.finish_result))
            if self._tool_limit_reached():
                detail = f"Tool call limit reached ({self._max_turns})"
                self._set_terminal_stop("tool_limit", detail=detail)
                return End(FinalResult(output="Tool call limit reached"))

        if isinstance(result, End):
            if self._policy_tools.finish_result is not None:
                if self._terminal_stop_reason is None:
                    self._record_finish_result_stop(self._policy_tools.finish_result)
                return End(FinalResult(output=self._policy_tools.finish_result))
            if self._terminal_stop_reason is not None:
                return result
            if isinstance(node, ModelRequestNode):
                response = self._last_model_response
                if response is None:
                    state = getattr(ctx, "state", None)
                    history_msgs = getattr(state, "message_history", None) or ()
                    for msg in reversed(history_msgs):
                        if isinstance(msg, ModelResponse):
                            response = msg
                            break
                if response is not None:
                    abnormal = self._handle_abnormal_finish_reason(response)
                    if abnormal is not None:
                        return abnormal
            text = _extract_plain_text(node, result)
            if text:
                self._history.append_note(self._turn, text)
            return self._retry_or_end_no_code(
                hint=_NO_CODE_RETRY_PROMPT,
                fallback_output=text or _NO_CODE_RETRY_PROMPT,
            )

        return result
