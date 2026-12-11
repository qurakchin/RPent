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

import json
import re
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from pydantic_ai import (
    BinaryContent,
    CallToolsNode,
    ModelRequestNode,
    ModelSettings,
    RunContext,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.capabilities.abstract import AgentNode, NodeResult
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.result import FinalResult
from pydantic_graph import End

from rpent.code_policy.runtime import MAX_SOURCE_BYTES
from rpent.planner.model_settings import ModelRequestOverrides
from rpent.planner.stateless.history import (
    DEFAULT_MAX_INPUT_TOKENS,
    CellRecord,
    HistoryStore,
    render_history_first_prompt,
)
from rpent.planner.stateless.observation import (
    ObservationCollector,
    ObservationSnapshot,
)
from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools
from rpent.utils.logging import get_logger

logger = get_logger("stateless")

PYTHON_TOOL_NAME = "python"
_ALLOWED_FINISH_REASONS = frozenset({"tool_call", "tool_calls", "stop", None})
_NO_CODE_RETRY_PROMPT = (
    "No Python cell was executed. Call the python tool to take action "
    "or call robo.finish(status=..., summary=...) inside Python."
)


def _validate_program(value: Any) -> str:
    """Validate one ``python(code=...)`` submission payload without executing it.

    Checks:
    1. ``value`` is a dict with strictly one key ``"code"`` (no extra fields).
    2. ``code`` is a non-empty ``str`` whose UTF-8 encoding is at most 64 KiB.
    3. ``compile(code, "<python_cell>", "exec")`` succeeds cleanly.
    """
    if not isinstance(value, dict):
        raise ValueError("python tool arguments must be a JSON object")
    keys = set(value.keys())
    if "code" not in keys:
        raise ValueError("missing required field: code")
    extra = sorted(keys - {"code"})
    if extra:
        raise ValueError(f"unexpected argument(s): {', '.join(extra)}")
    code = value["code"]
    if not isinstance(code, str):
        raise TypeError("code must be a string")
    if len(code) < 1:
        raise ValueError("code must be a non-empty string")
    if len(code.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise ValueError("Python source must be no larger than 64 KiB")
    compile(code, "<python_cell>", "exec")
    return code


def _parse_tool_call_args(call: ToolCallPart) -> dict[str, Any]:
    raw_args = call.args
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
        except json.JSONDecodeError as exc:
            raise ValueError("arguments must be a valid JSON object") from exc
        if not isinstance(parsed, dict):
            raise ValueError("python tool arguments must be a JSON object")
        return parsed
    raise ValueError("python tool arguments must be a JSON object")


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


class StatelessCompaction(AbstractCapability[Any]):
    """Rebuild each model request from deterministic history and fresh observation.

    Each turn increments the turn counter, resets per-turn cell admission on
    ``StatelessCodePolicyTools``, collects a read-only observation snapshot,
    and replaces ``request_context.messages`` with a single system+user request
    containing the history-first Markdown prompt and labeled camera images.
    Before ``CallToolsNode`` runs, responses are validated on the host so that
    abnormal finish reasons, multi-tool or non-python responses, and invalid
    Python submissions are rejected with zero side effects.
    """

    def __init__(
        self,
        policy_tools: StatelessCodePolicyTools,
        observation_collector: ObservationCollector,
        task_prompt: str,
        system_prompt: str = "",
        *,
        context_window: int | None = None,
        max_turns: int = 120,
        max_no_code_retries: int = 3,
        max_repair_attempts: int = 3,
        model_overrides: ModelRequestOverrides | None = None,
        output_dir: Path | str | None = None,
        history: HistoryStore | None = None,
    ) -> None:
        if max_turns < 1:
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
        self._history = history if history is not None else HistoryStore()
        self._turn = 0
        self._no_code_retries = 0
        self._repair_attempts = 0
        self._pending_repair = False
        self._pending_transient_retry = False
        self._pending_instruction: str | None = None
        self._last_snapshot: ObservationSnapshot | None = None
        self._last_observation_summary = ""
        self._abnormal_finish_reasons: list[tuple[int, str]] = []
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

    def prepare_transient_retry(self) -> None:
        """Keep the current turn and observation snapshot on the next retry request."""
        if self._turn > 0:
            self._pending_transient_retry = True

    def close(self) -> None:
        """Detach the cell-record callback from the underlying policy toolkit."""
        self._policy_tools.set_cell_callback(None)

    def _on_cell_record(self, record: CellRecord) -> None:
        """Persist a completed cell record into the deterministic history store."""
        self._history.append_cell(record)

    def _save_input_images(self, images: Sequence[Any]) -> None:
        if self._output_dir is None or not images:
            return
        img_dir = self._output_dir / "input-images"
        img_dir.mkdir(parents=True, exist_ok=True)
        for idx, img in enumerate(images):
            media_type = getattr(img, "media_type", "image/png")
            ext = ".jpg" if media_type == "image/jpeg" else ".png"
            raw_label = str(getattr(img, "label", "") or f"image_{idx}")
            safe_label = (
                re.sub(r"[^A-Za-z0-9._-]+", "_", raw_label).strip("_") or f"image_{idx}"
            )
            img_bytes = img.data if hasattr(img, "data") else img.image_bytes
            path = img_dir / f"turn_{self._turn:04d}_{idx:02d}_{safe_label}{ext}"
            path.write_bytes(img_bytes)

    def _save_submission(
        self, code: str, args: dict[str, Any], tool_call_id: str | None
    ) -> None:
        if self._output_dir is None:
            return
        sub_dir = self._output_dir / "submissions"
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / f"turn_{self._turn:04d}.py").write_text(code, encoding="utf-8")
        receipt = {
            "accepted": True,
            "planner_turn": self._turn,
            "tool_call_id": tool_call_id,
            "motion_attempted": False,
        }
        (sub_dir / f"turn_{self._turn:04d}.json").write_text(
            json.dumps(
                {"arguments": args, "receipt": receipt},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    def _apply_model_overrides(self, request_context: ModelRequestContext) -> None:
        settings = dict(request_context.model_settings or {})
        overrides = self._model_overrides
        if overrides is not None:
            for field_name in ("temperature", "top_p", "presence_penalty"):
                value = getattr(overrides, field_name)
                if value is not None:
                    settings[field_name] = float(value)
            if overrides.seed is not None:
                settings["seed"] = overrides.seed
            if overrides.extra_body is not None:
                settings["extra_body"] = deepcopy(overrides.extra_body)
            settings["parallel_tool_calls"] = (
                False
                if overrides.parallel_tool_calls is None
                else overrides.parallel_tool_calls
            )
        else:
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
        """Replace message history with a fresh history-first stateless prompt."""
        del ctx
        reusing_turn = self._pending_repair or self._pending_transient_retry
        self._pending_repair = False
        self._pending_transient_retry = False

        if reusing_turn and self._last_snapshot is not None:
            snapshot = self._last_snapshot
        else:
            self._turn += 1
            self._repair_attempts = 0
            self._policy_tools.begin_turn(self._turn)
            snapshot = self._observation_collector.collect()
            self._last_snapshot = snapshot
            self._last_observation_summary = snapshot.summary
            self._save_input_images(snapshot.images)

        extra_instruction = self._pending_instruction
        self._pending_instruction = None

        execution_limits = {
            **self._policy_tools.execution_limits,
            "max_cells": self._max_turns,
        }
        prompt_text = render_history_first_prompt(
            task_prompt=self._task_prompt,
            history=self._history,
            observation=snapshot,
            turn=self._turn,
            max_turns=self._max_turns,
            namespace_epoch=self._policy_tools.namespace_epoch,
            execution_limits=execution_limits,
            context_window=self._context_window,
            system_prompt=self._system_prompt,
            extra_instruction=extra_instruction,
        )

        user_parts: list[Any] = [prompt_text]
        for img in snapshot.images:
            if img.label:
                user_parts.append(img.label)
            img_bytes = img.data if hasattr(img, "data") else img.image_bytes
            user_parts.append(BinaryContent(data=img_bytes, media_type=img.media_type))

        request_context.messages = [
            ModelRequest(
                parts=[
                    SystemPromptPart(content=self._system_prompt),
                    UserPromptPart(content=user_parts),
                ]
            )
        ]

        self._apply_model_overrides(request_context)
        return request_context

    def _retry_or_end_no_code(
        self, *, hint: str, fallback_output: str
    ) -> NodeResult[Any]:
        if self._no_code_retries < self._max_no_code_retries:
            self._no_code_retries += 1
            self._pending_instruction = hint
            return ModelRequestNode(
                request=ModelRequest(parts=[UserPromptPart(content=hint)])
            )
        return End(FinalResult(output=fallback_output))

    def _validate_before_tool_call(
        self, result: CallToolsNode[Any, Any]
    ) -> NodeResult[Any]:
        response = result.model_response
        finish_reason = getattr(response, "finish_reason", None)
        if finish_reason not in _ALLOWED_FINISH_REASONS:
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
                hint = (
                    f"Previous response ended abnormally ({err_msg}). "
                    "No tool call was executed. Call the python tool with a "
                    "complete, concise Python cell."
                )
                self._pending_instruction = hint
                return ModelRequestNode(
                    request=ModelRequest(parts=[UserPromptPart(content=hint)])
                )
            if is_truncated:
                raise UnexpectedModelBehavior(
                    "Model exceeded token limit before any response was generated "
                    "(finish_reason=length)"
                )
            raise UnexpectedModelBehavior(err_msg)

        tool_calls = [part for part in response.parts if isinstance(part, ToolCallPart)]
        if len(tool_calls) != 1 or tool_calls[0].tool_name != PYTHON_TOOL_NAME:
            text = _extract_response_text(response.parts)
            if text:
                self._history.append_note(self._turn, text)
            if not tool_calls:
                hint = _NO_CODE_RETRY_PROMPT
            else:
                names = [call.tool_name for call in tool_calls]
                hint = (
                    f"Expected exactly one '{PYTHON_TOOL_NAME}' tool call per turn, "
                    f"got {names}. No action was executed. Call the python tool "
                    "exactly once."
                )
            return self._retry_or_end_no_code(hint=hint, fallback_output=text or hint)

        call = tool_calls[0]
        try:
            parsed_args = _parse_tool_call_args(call)
            code = _validate_program(parsed_args)
        except (ValueError, TypeError, SyntaxError) as exc:
            err_detail = f"{type(exc).__name__}: {exc}"
            if self._repair_attempts < self._max_repair_attempts:
                self._repair_attempts += 1
                self._pending_repair = True
                hint = (
                    f"Python submission rejected before execution ({err_detail}). "
                    "No cell was executed and no budget was consumed. Fix the code "
                    f"and call python(code=...) again (repair attempt "
                    f"{self._repair_attempts}/{self._max_repair_attempts})."
                )
                self._pending_instruction = hint
                return ModelRequestNode(
                    request=ModelRequest(parts=[UserPromptPart(content=hint)])
                )
            self._repair_attempts = 0
            exhausted_msg = (
                f"model did not submit valid source after "
                f"{self._max_repair_attempts} repair attempt(s): {err_detail}"
            )
            self._history.append_note(self._turn, exhausted_msg)
            return self._retry_or_end_no_code(
                hint=(f"{exhausted_msg}. Call the python tool with valid Python code."),
                fallback_output=exhausted_msg,
            )

        self._repair_attempts = 0
        self._pending_repair = False
        self._save_submission(code, parsed_args, call.tool_call_id)
        return result

    async def after_node_run(
        self,
        ctx: RunContext[Any],
        *,
        node: AgentNode[Any],
        result: NodeResult[Any],
    ) -> NodeResult[Any]:
        """Validate model outputs before tool execution and short-circuit on finish."""
        del ctx
        if isinstance(node, ModelRequestNode) and isinstance(result, CallToolsNode):
            return self._validate_before_tool_call(result)

        if isinstance(node, CallToolsNode):
            if self._policy_tools.cells_in_turn > 0:
                self._no_code_retries = 0
            if self._policy_tools.finish_result is not None:
                return End(FinalResult(output=self._policy_tools.finish_result))

        if isinstance(result, End):
            if self._policy_tools.finish_result is not None:
                return End(FinalResult(output=self._policy_tools.finish_result))
            text = _extract_plain_text(node, result)
            if text:
                self._history.append_note(self._turn, text)
            if self._no_code_retries < self._max_no_code_retries:
                self._no_code_retries += 1
                self._pending_instruction = _NO_CODE_RETRY_PROMPT
                return ModelRequestNode(
                    request=ModelRequest(
                        parts=[UserPromptPart(content=_NO_CODE_RETRY_PROMPT)]
                    )
                )

        return result
