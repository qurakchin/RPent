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

"""Single-copy cell execution history and history-first prompt rendering."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rpent.planner.stateless.contracts import (
    DEFAULT_MAX_INPUT_TOKENS as DEFAULT_MAX_INPUT_TOKENS,
)
from rpent.planner.stateless.contracts import (
    IMAGE_TOKEN_ESTIMATE,
    InputTokenBudgetExceeded,
    ToolCallRecord,
)
from rpent.planner.stateless.contracts import (
    estimate_tokens as estimate_tokens,
)
from rpent.planner.stateless.contracts import (
    sanitize_json_value as sanitize_json_value,
)

if TYPE_CHECKING:
    from rpent.planner.stateless.observation import ObservationSnapshot

BUDGET_SCOPE_NOTE = (
    "ACT-call and execution-time limits reset for every cell; task cells do not "
    "reset. Continue while task budget remains and native success is false."
)

_BULKY_RESULT_KEYS = frozenset({"images", "image"})
_HEADER_PREFIX = "FULL_FEEDBACK\n"
_HISTORY_SECTION = "Prior cells and their complete ACT receipts, in execution order:\n"
_CURRENT_SECTION = "CURRENT_CONTEXT (latest state, limits and budget):\n"


@dataclass
class CellRecord:
    """Recorded structured outcome of one Python cell executed in a stateless turn."""

    cell_id: int
    turn: int
    code: str
    epoch: int = 0
    namespace_reset: bool = False
    calls: tuple[dict[str, Any], ...] = ()
    act_range: tuple[int, int] | None = None
    elapsed_s: float = 0.0
    stop_reason: str = "completed"
    stop_source: str | None = None
    error: str | None = None
    finished: bool = False
    assistant_note: str | None = None


def _strip_bulky_fields(value: Any) -> Any:
    return sanitize_json_value(value, strip_keys=_BULKY_RESULT_KEYS)


def _project_call_result(call: Mapping[str, Any]) -> dict[str, Any]:
    """Project one raw ``robo.*`` call record into a structured ACT receipt."""
    tool_name = call.get("tool")
    arguments = call.get("arguments")
    act: dict[str, Any] = {"primitive": tool_name}
    if isinstance(arguments, Mapping):
        for key, value in arguments.items():
            key_str = str(key)
            if key_str != "primitive":
                act[key_str] = sanitize_json_value(value)

    if "result" in call:
        raw = call["result"]
        if isinstance(raw, Mapping) and "result" in raw and "state" in raw:
            projected_result = _strip_bulky_fields(raw["result"])
        else:
            projected_result = _strip_bulky_fields(raw)
        if (
            "error" in call
            and isinstance(projected_result, dict)
            and "error" not in projected_result
        ):
            projected_result["error"] = call["error"]
    elif "error" in call:
        projected_result = {"error": call["error"]}
    else:
        projected_result = {}

    return {"act": act, "result": projected_result}


def _dump(value: Any) -> str:
    return json.dumps(
        sanitize_json_value(value),
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        default=str,
    )


def _format_cell_event(
    record: CellRecord,
    *,
    act_range: tuple[int, int],
    compact: bool = False,
) -> dict[str, Any]:
    start, end = act_range
    code_text = "[omitted for context budget]" if compact else record.code
    cell_payload: dict[str, Any] = {
        "cell_id": f"cell_{record.cell_id:06d}",
        "cell": record.cell_id,
        "turn": record.turn,
        "epoch": record.epoch,
        "code": code_text,
        "error": record.error,
        "finished": record.finished,
        "namespace_reset": record.namespace_reset,
        "stop_reason": record.stop_reason,
        "primitive_call_count": len(record.calls),
        "elapsed_s": round(float(record.elapsed_s), 4),
        "act_range": [start, end],
    }
    if record.assistant_note:
        cell_payload["assistant_note"] = (
            "[omitted for context budget]" if compact else record.assistant_note
        )
    if compact:
        act_feedback: list[dict[str, Any]] = (
            [{"omitted_act_calls": len(record.calls)}] if record.calls else []
        )
    else:
        act_feedback = [_project_call_result(call) for call in record.calls]
    return {"cell": cell_payload, "act_feedback": act_feedback}


def _format_operator_tool_call_event(
    record: ToolCallRecord, *, compact: bool = False
) -> dict[str, Any]:
    return {
        "kind": "operator_tool_call",
        "turn": record.turn,
        "tool": record.tool_name,
        "arguments": (
            "[omitted for context budget]"
            if compact
            else sanitize_json_value(record.arguments)
        ),
        "result": (
            "[omitted for context budget]"
            if compact
            else _strip_bulky_fields(record.result)
        ),
        "is_error": record.is_error,
    }


class HistoryStore:
    """In-memory store of executed cells with continuous ``act_range`` tracking."""

    def __init__(self) -> None:
        self._records: list[CellRecord] = []
        self._notes: list[tuple[int, str]] = []
        self._operator_tool_calls: list[ToolCallRecord] = []
        self._timeline: list[
            tuple[int, int, CellRecord | tuple[int, str] | ToolCallRecord]
        ] = []
        self._next_act_index: int = 0
        self._cell_line_cache: dict[
            int, tuple[tuple[int, int], str | None, str, int]
        ] = {}
        self._note_line_cache: dict[tuple[int, str], tuple[str, int]] = {}
        self._tool_call_line_cache: dict[int, tuple[str, int]] = {}

    @property
    def records(self) -> list[CellRecord]:
        return list(self._records)

    @property
    def notes(self) -> list[tuple[int, str]]:
        return list(self._notes)

    @property
    def operator_tool_calls(self) -> list[ToolCallRecord]:
        return list(self._operator_tool_calls)

    @property
    def cell_count(self) -> int:
        return len(self._records)

    @property
    def total_act_calls(self) -> int:
        return self._next_act_index

    def append_cell(self, record: CellRecord) -> None:
        """Record an executed Python cell and assign its continuous ``act_range``."""
        call_count = len(record.calls)
        if record.act_range is None:
            start = self._next_act_index
            end = start + call_count
            record.act_range = (start, end)
            self._next_act_index = end
        else:
            start, end = record.act_range
            if end - start != call_count:
                raise ValueError(
                    "cell record act_range does not match the number of calls"
                )
            self._next_act_index = max(self._next_act_index, end)
        self._records.append(record)
        self._timeline.append((record.turn, len(self._timeline), record))

    def append_note(self, turn: int, note: str) -> None:
        """Record a no-code assistant note for a turn."""
        cleaned = note.strip()
        if not cleaned:
            return
        entry = (turn, cleaned)
        self._notes.append(entry)
        self._timeline.append((turn, len(self._timeline), entry))

    def append_operator_tool_call(self, record: ToolCallRecord) -> None:
        """Record an operator tool call so its outcome persists across turns."""
        self._operator_tool_calls.append(record)
        self._timeline.append((record.turn, len(self._timeline), record))

    def iter_timeline(self) -> list[CellRecord | tuple[int, str] | ToolCallRecord]:
        """Return cells, operator tool calls, and assistant notes ordered by turn and insertion order."""
        return [
            item for _, _, item in sorted(self._timeline, key=lambda x: (x[0], x[1]))
        ]

    def render_cell_line(
        self, record: CellRecord, act_range: tuple[int, int]
    ) -> tuple[str, int]:
        """Return cached ``(jsonl_line, utf8_bytes_with_newline)`` for one full cell."""
        key = id(record)
        cached = self._cell_line_cache.get(key)
        if cached is not None:
            cached_range, cached_note, line, line_bytes = cached
            if cached_range == act_range and cached_note == record.assistant_note:
                return line, line_bytes
        line = _dump(_format_cell_event(record, act_range=act_range, compact=False))
        line_bytes = len(line.encode("utf-8")) + 1
        self._cell_line_cache[key] = (act_range, record.assistant_note, line, line_bytes)
        return line, line_bytes

    def render_note_line(self, turn: int, text: str) -> tuple[str, int]:
        """Return cached ``(jsonl_line, utf8_bytes_with_newline)`` for one assistant note."""
        key = (turn, text)
        cached = self._note_line_cache.get(key)
        if cached is not None:
            return cached
        line = _dump({"assistant_note": {"turn": turn, "text": text}})
        line_bytes = len(line.encode("utf-8")) + 1
        self._note_line_cache[key] = (line, line_bytes)
        return line, line_bytes

    def render_operator_tool_call_line(self, record: ToolCallRecord) -> tuple[str, int]:
        """Return cached ``(jsonl_line, utf8_bytes_with_newline)`` for one operator tool call."""
        key = id(record)
        cached = self._tool_call_line_cache.get(key)
        if cached is not None:
            return cached
        line = _dump(_format_operator_tool_call_event(record, compact=False))
        line_bytes = len(line.encode("utf-8")) + 1
        self._tool_call_line_cache[key] = (line, line_bytes)
        return line, line_bytes


def render_history_first_prompt_parts(
    *,
    task_prompt: str,
    history: HistoryStore,
    observation: ObservationSnapshot,
    turn: int,
    max_turns: int,
    namespace_epoch: int = 0,
    execution_limits: dict[str, Any] | None = None,
    context_window: int | None = None,
    system_prompt: str = "",
    extra_instruction: str | None = None,
    fail_closed: bool = False,
) -> tuple[str, str]:
    """Render deterministic JSONL prompt split into ``(static_prefix, dynamic_suffix)``.

    ``static_prefix`` contains the task and monotonic cell history so prompt
    caches (e.g. Anthropic ``CachePoint``) can reuse prior turns across steps.
    ``dynamic_suffix`` contains the per-turn observation, limits, and budget.
    """
    timeline = history.iter_timeline()

    offset = 0
    resolved_ranges: list[tuple[int, int] | None] = []
    full_lines: list[str] = []
    full_line_bytes: list[int] = []
    for item in timeline:
        if isinstance(item, CellRecord):
            if item.act_range is not None:
                act_range = item.act_range
                offset = max(offset, act_range[1])
            else:
                act_range = (offset, offset + len(item.calls))
                offset = act_range[1]
            resolved_ranges.append(act_range)
            line, nbytes = history.render_cell_line(item, act_range)
            full_lines.append(line)
            full_line_bytes.append(nbytes)
        elif isinstance(item, ToolCallRecord):
            resolved_ranges.append(None)
            line, nbytes = history.render_operator_tool_call_line(item)
            full_lines.append(line)
            full_line_bytes.append(nbytes)
        else:
            note_turn, note_text = item
            resolved_ranges.append(None)
            line, nbytes = history.render_note_line(note_turn, note_text)
            full_lines.append(line)
            full_line_bytes.append(nbytes)

    limits_dict: dict[str, Any] = {
        "max_cells": max_turns,
        **(dict(execution_limits) if execution_limits is not None else {}),
    }
    max_cells = int(limits_dict.get("max_cells", max_turns))
    cells_executed = history.cell_count
    obs_payload: Any = (
        sanitize_json_value(observation.state)
        if observation.state is not None
        else observation.text
    )

    current_context: dict[str, Any] = {
        "turn": turn,
        "namespace_epoch": namespace_epoch,
        "limits": limits_dict,
        "budget": {
            "task_cells_limit": max_cells,
            "task_cells_executed": cells_executed,
            "task_cells_remaining": max(0, max_cells - cells_executed),
            "act_calls_per_cell_limit": limits_dict.get("max_act_calls"),
            "execution_seconds_per_cell": limits_dict.get("timeout_s"),
            "scope": BUDGET_SCOPE_NOTE,
        },
        "observation": obs_payload,
    }
    if observation.step_index is not None:
        current_context["step_index"] = observation.step_index
    if observation.images:
        current_context["attached_images"] = [img.label for img in observation.images]

    task_section = f"TASK:\n{task_prompt.strip()}\n"
    current_blob = _CURRENT_SECTION + _dump(current_context)
    instruction_suffix = (
        f"\n\nINSTRUCTION:\n{extra_instruction.strip()}"
        if extra_instruction and extra_instruction.strip()
        else ""
    )
    dynamic_suffix = current_blob + instruction_suffix

    static_header = _HEADER_PREFIX + task_section + _HISTORY_SECTION
    header_bytes = len(static_header.encode("utf-8"))

    def _assemble_static(lines: list[str]) -> str:
        body = "".join(f"{line}\n" for line in lines)
        return static_header + body

    limit = DEFAULT_MAX_INPUT_TOKENS if context_window is None else context_window
    image_count = len(observation.images)
    system_bytes = len(system_prompt.encode("utf-8"))
    dynamic_bytes = len(dynamic_suffix.encode("utf-8"))
    fixed_bytes = system_bytes + header_bytes + dynamic_bytes
    image_tokens = image_count * IMAGE_TOKEN_ESTIMATE

    def _estimated_tokens(cur_body_bytes: int) -> int:
        return (fixed_bytes + cur_body_bytes) // 3 + image_tokens

    body_bytes = sum(full_line_bytes)
    estimated = _estimated_tokens(body_bytes)
    if estimated <= limit:
        return _assemble_static(full_lines), dynamic_suffix

    if fail_closed:
        raise InputTokenBudgetExceeded(estimated_tokens=estimated, limit=limit)

    # Lazily compute compact lines only when the prompt actually exceeds budget.
    def _compact_line(idx: int) -> tuple[str, int]:
        item = timeline[idx]
        if isinstance(item, CellRecord):
            act_range = resolved_ranges[idx]
            assert act_range is not None
            text = _dump(_format_cell_event(item, act_range=act_range, compact=True))
        elif isinstance(item, ToolCallRecord):
            text = _dump(_format_operator_tool_call_event(item, compact=True))
        else:
            note_turn, _ = item
            text = _dump(
                {
                    "assistant_note": {
                        "turn": note_turn,
                        "text": "[omitted for context budget]",
                    }
                }
            )
        return text, len(text.encode("utf-8")) + 1

    # Compact oldest entries first while keeping the newest entry intact.
    lines = list(full_lines)
    line_bytes = list(full_line_bytes)
    for idx in range(len(lines) - 1):
        compact_str, compact_b = _compact_line(idx)
        body_bytes += compact_b - line_bytes[idx]
        lines[idx] = compact_str
        line_bytes[idx] = compact_b
        estimated = _estimated_tokens(body_bytes)
        if estimated <= limit:
            return _assemble_static(lines), dynamic_suffix

    # Drop oldest compacted entries while preserving a marker and the latest entry.
    start_idx = 0
    dropped = 0
    while len(lines) - start_idx > 1 and estimated > limit:
        body_bytes -= line_bytes[start_idx]
        start_idx += 1
        dropped += 1
        marker = _dump({"omitted_earlier_entries": dropped})
        marker_b = len(marker.encode("utf-8")) + 1
        estimated = _estimated_tokens(marker_b + body_bytes)
        if estimated <= limit:
            return _assemble_static([marker, *lines[start_idx:]]), dynamic_suffix

    # Compact the newest entry as a final fallback before failing closed.
    if timeline:
        prefix_lines = (
            [_dump({"omitted_earlier_entries": dropped})] if dropped > 0 else []
        )
        prefix_b = (len(prefix_lines[0].encode("utf-8")) + 1) if prefix_lines else 0
        last_str, last_b = _compact_line(len(timeline) - 1)
        estimated = _estimated_tokens(prefix_b + last_b)
        if estimated <= limit:
            return _assemble_static([*prefix_lines, last_str]), dynamic_suffix

    raise InputTokenBudgetExceeded(estimated_tokens=estimated, limit=limit)


def render_history_first_prompt(
    *,
    task_prompt: str,
    history: HistoryStore,
    observation: ObservationSnapshot,
    turn: int,
    max_turns: int,
    namespace_epoch: int = 0,
    execution_limits: dict[str, Any] | None = None,
    context_window: int | None = None,
    system_prompt: str = "",
    extra_instruction: str | None = None,
    fail_closed: bool = False,
) -> str:
    """Render a single deterministic history-first JSONL prompt string."""
    static_prefix, dynamic_suffix = render_history_first_prompt_parts(
        task_prompt=task_prompt,
        history=history,
        observation=observation,
        turn=turn,
        max_turns=max_turns,
        namespace_epoch=namespace_epoch,
        execution_limits=execution_limits,
        context_window=context_window,
        system_prompt=system_prompt,
        extra_instruction=extra_instruction,
        fail_closed=fail_closed,
    )
    return static_prefix + dynamic_suffix
