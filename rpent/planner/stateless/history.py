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

"""Cell execution history storage and history-first prompt rendering."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_MAX_OUTPUT_CHARS = 2000
_MAX_RESULT_CHARS = 1200
_TOKENS_PER_IMAGE = 1200
_BUDGET_RATIO = 0.70
_BULKY_KEYS = frozenset({"image", "images"})


@dataclass
class CellRecord:
    """Recorded outcome of one Python cell executed in a stateless turn."""

    turn: int
    cell: int
    namespace_epoch: int
    code: str
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    primitive_call_count: int = 0
    finished: bool = False
    interrupted: bool = False
    timed_out: bool = False
    namespace_reset: bool = False
    last_tool_result: dict[str, Any] | None = None


@dataclass
class ToolCallRecord:
    """Recorded top-level tool call and its result from one stateless turn.

    A stateless request is rebuilt from history alone, so a call the planner
    made outside a Python cell has to be stored here for the next turn to see
    both the arguments it sent and the answer it received. A rejected call
    never reached the tool, so ``rejected`` records why the planner has to
    send it differently.
    """

    turn: int
    tool_name: str
    arguments: str
    result: str
    rejected: bool = False


_Entry = CellRecord | ToolCallRecord | tuple[int, str]


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n... [truncated]"


def _strip_bulky(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _strip_bulky(item)
            for key, item in value.items()
            if key not in _BULKY_KEYS
        }
    if isinstance(value, list):
        return [_strip_bulky(item) for item in value]
    return value


def _estimate_tokens(text: str, image_count: int) -> int:
    return len(text) // 4 + max(0, image_count) * _TOKENS_PER_IMAGE


def _cell_status(record: CellRecord) -> str:
    flags: list[str] = []
    if record.finished:
        flags.append("finished")
    if record.timed_out:
        flags.append("timed_out")
    elif record.interrupted:
        flags.append("interrupted")
    if record.error and not record.timed_out and not record.interrupted:
        flags.append("error")
    if record.namespace_reset:
        flags.append("namespace_reset")
    return ", ".join(flags) if flags else "ok"


def _render_cell_full(record: CellRecord) -> str:
    status = _cell_status(record)
    header = (
        f"### Turn {record.turn} — Cell {record.cell} "
        f"(epoch={record.namespace_epoch}, calls={record.primitive_call_count}, "
        f"status={status})"
    )
    parts = [header]
    if record.namespace_reset:
        parts.append(
            "_Note: Python namespace was reset after this cell; prior variables "
            "are no longer defined._"
        )
    parts.append(f"```python\n{record.code.rstrip()}\n```")
    if record.stdout.strip():
        stdout = _truncate(record.stdout.strip(), _MAX_OUTPUT_CHARS)
        parts.append(f"**stdout:**\n```\n{stdout}\n```")
    if record.stderr.strip():
        stderr = _truncate(record.stderr.strip(), _MAX_OUTPUT_CHARS)
        parts.append(f"**stderr:**\n```\n{stderr}\n```")
    if record.error:
        parts.append(f"**error:** {_truncate(record.error.strip(), _MAX_OUTPUT_CHARS)}")
    if record.last_tool_result is not None:
        compact = json.dumps(
            _strip_bulky(record.last_tool_result),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        parts.append(f"**last_tool_result:** `{_truncate(compact, _MAX_RESULT_CHARS)}`")
    return "\n".join(parts)


def _render_cell_compact(record: CellRecord) -> str:
    status = _cell_status(record)
    return (
        f"- Turn {record.turn}, Cell {record.cell} "
        f"(epoch={record.namespace_epoch}, calls={record.primitive_call_count}, "
        f"status={status}): [omitted for context budget]"
    )


def _render_tool_call_full(record: ToolCallRecord) -> str:
    outcome = "rejected" if record.rejected else "result"
    return (
        f"### Turn {record.turn} — Tool Call `{record.tool_name}`\n"
        f"**arguments:** `{_truncate(record.arguments, _MAX_RESULT_CHARS)}`\n"
        f"**{outcome}:** `{_truncate(record.result, _MAX_RESULT_CHARS)}`"
    )


def _render_tool_call_compact(record: ToolCallRecord) -> str:
    return (
        f"- Turn {record.turn}, tool call `{record.tool_name}`: "
        "[omitted for context budget]"
    )


def _render_entry_full(entry: _Entry) -> str:
    if isinstance(entry, CellRecord):
        return _render_cell_full(entry)
    if isinstance(entry, ToolCallRecord):
        return _render_tool_call_full(entry)
    return (
        f"### Turn {entry[0]} — Assistant Note\n"
        f"{_truncate(entry[1], _MAX_OUTPUT_CHARS)}"
    )


def _render_entry_compact(entry: _Entry) -> str:
    if isinstance(entry, CellRecord):
        return _render_cell_compact(entry)
    if isinstance(entry, ToolCallRecord):
        return _render_tool_call_compact(entry)
    return f"- Turn {entry[0]} assistant note: [omitted for context budget]"


class HistoryStore:
    """In-memory store of executed cells, tool calls, and no-code notes."""

    def __init__(self) -> None:
        self.records: list[CellRecord] = []
        self.notes: list[tuple[int, str]] = []
        self.tool_calls: list[ToolCallRecord] = []
        self._timeline: list[tuple[int, int, _Entry]] = []

    def append_cell(self, record: CellRecord) -> None:
        """Record an executed Python cell."""
        self.records.append(record)
        self._timeline.append((record.turn, len(self._timeline), record))

    def append_tool_call(self, record: ToolCallRecord) -> None:
        """Record a top-level tool call and the result the planner received."""
        self.tool_calls.append(record)
        self._timeline.append((record.turn, len(self._timeline), record))

    def append_note(self, turn: int, note: str) -> None:
        """Record a no-code assistant note for a turn."""
        cleaned = note.strip()
        if not cleaned:
            return
        entry = (turn, cleaned)
        self.notes.append(entry)
        self._timeline.append((turn, len(self._timeline), entry))

    def render_history_first_prompt(
        self,
        *,
        task_prompt: str,
        observation_summary: str,
        current_turn: int,
        context_window: int | None = None,
        image_count: int = 0,
    ) -> str:
        """Render a deterministic history-first Markdown prompt for the next turn."""
        ordered = [
            item for _, _, item in sorted(self._timeline, key=lambda x: (x[0], x[1]))
        ]
        full_blocks = [_render_entry_full(item) for item in ordered]
        compact_blocks = [_render_entry_compact(item) for item in ordered]

        obs_body = observation_summary.strip() or "(no observation recorded)"
        if image_count > 0:
            obs_body += f"\n\nAttached images: {image_count} current camera view(s)."

        def _assemble(blocks: list[str]) -> str:
            sections = [f"## Task\n{task_prompt.strip()}"]
            if blocks:
                sections.append("## Execution History\n" + "\n\n".join(blocks))
            sections.append(f"## Current Observation (Turn {current_turn})\n{obs_body}")
            return "\n\n".join(sections)

        rendered = _assemble(full_blocks)
        if context_window is None or not full_blocks:
            return rendered

        budget = int(context_window * _BUDGET_RATIO)
        if _estimate_tokens(rendered, image_count) <= budget:
            return rendered

        blocks = list(full_blocks)
        # Compact oldest entries first while keeping the latest entry intact.
        for idx in range(len(blocks) - 1):
            blocks[idx] = compact_blocks[idx]
            rendered = _assemble(blocks)
            if _estimate_tokens(rendered, image_count) <= budget:
                return rendered

        # Drop oldest compacted summaries if still over budget.
        dropped = 0
        while len(blocks) > 1 and _estimate_tokens(rendered, image_count) > budget:
            blocks.pop(0)
            dropped += 1
            notice = (
                f"- ... ({dropped} earlier history entries omitted for context budget)"
            )
            rendered = _assemble([notice, *blocks])

        return rendered
