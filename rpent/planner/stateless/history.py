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
import math
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rpent.prompt.stateless_code import FEEDBACK_POLICY as FEEDBACK_POLICY
from rpent.prompt.stateless_code import FULL_FEEDBACK_LAYOUT as FULL_FEEDBACK_LAYOUT

if TYPE_CHECKING:
    from rpent.planner.stateless.observation import ObservationSnapshot

DEFAULT_MAX_INPUT_TOKENS = 300_000
HISTORY_INPUT_POLICY = "single_copy_cells_and_acts.v1"

BUDGET_SCOPE_NOTE = (
    "ACT-call and execution-time limits reset for every cell; task cells do not "
    "reset. Continue while task budget remains and native success is false."
)

_TOKENS_PER_IMAGE = 1200
_BULKY_RESULT_KEYS = frozenset({"images", "image"})
_HEADER_PREFIX = f"FULL_FEEDBACK {FULL_FEEDBACK_LAYOUT}\n"
_HISTORY_SECTION = "Prior cells and their complete ACT receipts, in execution order:\n"
_CURRENT_SECTION = "CURRENT_CONTEXT (latest state, limits and budget):\n"
_CODE_TRUNCATION_MARKER = "\n... [truncated for context budget] ...\n"


class ContextBudgetExceededError(Exception):
    """Raised when the rendered stateless prompt exceeds the input token budget."""

    def __init__(self, *, estimated_tokens: int, limit: int) -> None:
        self.estimated_tokens = estimated_tokens
        self.limit = limit
        super().__init__(
            f"token_window_exceeded: estimated_input_tokens={estimated_tokens} "
            f"limit={limit}"
        )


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


def estimate_tokens(text: str, *, image_count: int = 0) -> int:
    """Conservatively estimate input tokens from UTF-8 bytes and attached images."""
    return len(text.encode("utf-8")) // 3 + max(0, image_count) * _TOKENS_PER_IMAGE


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _sanitize_json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_value(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_json_value(item) for item in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<bytes len={len(value)}>"
    if hasattr(value, "shape") and hasattr(value, "dtype"):
        size = _array_size(value)
        if size is None or size > _MAX_INLINE_ARRAY_SIZE:
            return _format_array_placeholder(value)
        tolist = getattr(value, "tolist", None)
        if callable(tolist):
            try:
                return _sanitize_json_value(tolist())
            except Exception:
                return _format_array_placeholder(value)
        return _format_array_placeholder(value)
    try:
        return deepcopy(value)
    except Exception:
        return str(value)


_MAX_INLINE_ARRAY_SIZE = 64


def _array_size(value: Any) -> int | None:
    shape = getattr(value, "shape", None)
    if not isinstance(shape, tuple):
        return None
    total = 1
    for dim in shape:
        if not isinstance(dim, int) or dim < 0:
            return None
        total *= dim
    return total


def _format_array_placeholder(value: Any) -> str:
    shape = getattr(value, "shape", "?")
    dtype = getattr(value, "dtype", "?")
    return f"<ndarray shape={shape} dtype={dtype}>"


def _strip_bulky_fields(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, Mapping):
        return {
            str(key): _strip_bulky_fields(item)
            for key, item in value.items()
            if str(key) not in _BULKY_RESULT_KEYS
        }
    if isinstance(value, list):
        return [_strip_bulky_fields(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_bulky_fields(item) for item in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<bytes len={len(value)}>"
    if hasattr(value, "shape") and hasattr(value, "dtype"):
        size = _array_size(value)
        if size is None or size > _MAX_INLINE_ARRAY_SIZE:
            return _format_array_placeholder(value)
        tolist = getattr(value, "tolist", None)
        if callable(tolist):
            try:
                return _strip_bulky_fields(tolist())
            except Exception:
                return _format_array_placeholder(value)
        return _format_array_placeholder(value)
    try:
        return deepcopy(value)
    except Exception:
        return str(value)


def _project_call_result(call: Mapping[str, Any]) -> dict[str, Any]:
    """Project one raw ``robo.*`` call record into a structured ACT receipt.

    If the tool returned a mapping containing both ``"result"`` and ``"state"``,
    keep only ``"result"`` (dropping the repeated environment snapshot) and
    recursively strip bulky image fields. Otherwise keep top-level ``"state"``
    and recursively strip ``image``/``images`` fields.
    """
    tool_name = call.get("tool")
    arguments = call.get("arguments")
    act: dict[str, Any] = {"primitive": tool_name}
    if isinstance(arguments, Mapping):
        for key, value in arguments.items():
            key_str = str(key)
            if key_str != "primitive":
                act[key_str] = _sanitize_json_value(value)

    if "result" in call:
        raw = call["result"]
        if isinstance(raw, Mapping) and "result" in raw and "state" in raw:
            projected_result = _strip_bulky_fields(raw["result"])
        elif isinstance(raw, Mapping):
            projected_result = _strip_bulky_fields(raw)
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
        _sanitize_json_value(value),
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        default=str,
    )


def _truncate_code_head_tail(code: str, keep_chars: int) -> str:
    if keep_chars <= 0:
        return _CODE_TRUNCATION_MARKER
    if keep_chars >= len(code):
        return code
    head = keep_chars // 2
    tail = keep_chars - head
    if tail > 0:
        return f"{code[:head]}{_CODE_TRUNCATION_MARKER}{code[-tail:]}"
    return f"{code[:head]}{_CODE_TRUNCATION_MARKER}"


def _format_cell_event(
    record: CellRecord,
    *,
    act_range: tuple[int, int],
    compact: bool = False,
    code_override: str | None = None,
) -> dict[str, Any]:
    start, end = act_range
    code_text = (
        "[omitted for context budget]"
        if compact
        else (record.code if code_override is None else code_override)
    )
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


class HistoryStore:
    """In-memory store of executed cells with continuous ``act_range`` tracking."""

    def __init__(self) -> None:
        self._records: list[CellRecord] = []
        self._notes: list[tuple[int, str]] = []
        self._timeline: list[tuple[int, int, CellRecord | tuple[int, str]]] = []
        self._next_act_index: int = 0

    @property
    def records(self) -> list[CellRecord]:
        """Return executed cell records in execution order."""
        return list(self._records)

    @property
    def notes(self) -> list[tuple[int, str]]:
        """Return recorded no-code assistant notes."""
        return list(self._notes)

    @property
    def cell_count(self) -> int:
        """Return the total number of executed cells."""
        return len(self._records)

    @property
    def total_act_calls(self) -> int:
        """Return the cumulative count of ``robo.*`` calls across all recorded cells."""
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

    def iter_timeline(self) -> list[CellRecord | tuple[int, str]]:
        """Return cells and assistant notes ordered by turn and insertion order."""
        return [
            item for _, _, item in sorted(self._timeline, key=lambda x: (x[0], x[1]))
        ]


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
    """Render a deterministic ``full_feedback.history_first.v1`` JSONL prompt."""
    timeline = history.iter_timeline()

    offset = 0
    full_lines: list[str] = []
    compact_lines: list[str] = []
    last_cell_act_range: tuple[int, int] | None = None
    for item in timeline:
        if isinstance(item, CellRecord):
            if item.act_range is not None:
                act_range = item.act_range
                offset = max(offset, act_range[1])
            else:
                act_range = (offset, offset + len(item.calls))
                offset = act_range[1]
            last_cell_act_range = act_range
            full_lines.append(
                _dump(_format_cell_event(item, act_range=act_range, compact=False))
            )
            compact_lines.append(
                _dump(_format_cell_event(item, act_range=act_range, compact=True))
            )
        else:
            note_turn, note_text = item
            full_lines.append(
                _dump({"assistant_note": {"turn": note_turn, "text": note_text}})
            )
            compact_lines.append(
                _dump(
                    {
                        "assistant_note": {
                            "turn": note_turn,
                            "text": "[omitted for context budget]",
                        }
                    }
                )
            )

    limits_dict: dict[str, Any] = {
        "max_cells": max_turns,
        **(dict(execution_limits) if execution_limits is not None else {}),
    }
    max_cells = int(limits_dict.get("max_cells", max_turns))
    cells_executed = history.cell_count
    obs_payload: Any = (
        _sanitize_json_value(observation.state)
        if observation.state is not None
        else observation.text
    )

    current_context: dict[str, Any] = {
        "history_policy": HISTORY_INPUT_POLICY,
        "feedback_policy": FEEDBACK_POLICY,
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

    def _assemble(lines: list[str]) -> str:
        body = "".join(f"{line}\n" for line in lines)
        return (
            _HEADER_PREFIX
            + task_section
            + _HISTORY_SECTION
            + body
            + current_blob
            + instruction_suffix
        )

    limit = DEFAULT_MAX_INPUT_TOKENS if context_window is None else context_window
    image_count = len(observation.images)
    system_bytes = len(system_prompt.encode("utf-8"))

    def _total_estimated_tokens(rendered_text: str) -> int:
        return (
            system_bytes + len(rendered_text.encode("utf-8"))
        ) // 3 + image_count * _TOKENS_PER_IMAGE

    rendered = _assemble(full_lines)
    estimated = _total_estimated_tokens(rendered)
    if estimated <= limit:
        return rendered

    if fail_closed:
        raise ContextBudgetExceededError(estimated_tokens=estimated, limit=limit)

    # Compact oldest entries first while keeping the newest entry intact.
    lines = list(full_lines)
    for idx in range(len(lines) - 1):
        lines[idx] = compact_lines[idx]
        rendered = _assemble(lines)
        estimated = _total_estimated_tokens(rendered)
        if estimated <= limit:
            return rendered

    # Drop oldest compacted entries while preserving a marker and the latest entry.
    dropped = 0
    while len(lines) > 1 and estimated > limit:
        lines.pop(0)
        dropped += 1
        marker = _dump({"omitted_earlier_entries": dropped})
        rendered = _assemble([marker, *lines])
        estimated = _total_estimated_tokens(rendered)
        if estimated <= limit:
            return rendered

    # If only the newest entry remains and it is a CellRecord with large code,
    # apply bounded head+tail code truncation before falling back to full compaction.
    prefix_lines = [_dump({"omitted_earlier_entries": dropped})] if dropped > 0 else []
    if timeline and isinstance(timeline[-1], CellRecord) and timeline[-1].code:
        last_record = timeline[-1]
        assert last_cell_act_range is not None

        def _render_with_code_chars(keep_chars: int) -> tuple[str, int]:
            truncated = _truncate_code_head_tail(last_record.code, keep_chars)
            event_line = _dump(
                _format_cell_event(
                    last_record,
                    act_range=last_cell_act_range,
                    compact=False,
                    code_override=truncated,
                )
            )
            candidate = _assemble([*prefix_lines, event_line])
            return candidate, _total_estimated_tokens(candidate)

        min_rendered, min_estimated = _render_with_code_chars(0)
        if min_estimated <= limit:
            best_rendered = min_rendered
            lo = 0
            hi = len(last_record.code) - 1
            while lo <= hi:
                mid = (lo + hi) // 2
                cand_rendered, cand_estimated = _render_with_code_chars(mid)
                if cand_estimated <= limit:
                    best_rendered = cand_rendered
                    lo = mid + 1
                else:
                    hi = mid - 1
            return best_rendered

    # Compact the newest entry as a final fallback before failing closed.
    if compact_lines:
        final_lines = [*prefix_lines, compact_lines[-1]]
        rendered = _assemble(final_lines)
        estimated = _total_estimated_tokens(rendered)
        if estimated <= limit:
            return rendered

    raise ContextBudgetExceededError(estimated_tokens=estimated, limit=limit)
