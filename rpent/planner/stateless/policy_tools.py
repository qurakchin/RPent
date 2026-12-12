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

"""Stateless single-cell-per-turn wrapper over CodePolicyTools."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any

from rpent.code_policy.toolkit import (
    OPERATOR_TOOLS,
    CodePolicyCallLimitError,
    CodePolicyTools,
)
from rpent.planner.stateless.history import CellRecord
from rpent.tools.base import ToolResult
from rpent.tools.toolkit import Toolkit

_ONE_CELL_ERROR = "Only one python cell is allowed per turn in stateless mode"
_FINISHED_ERROR = "Task already finished; no further python cells allowed"


def reject_stateless_codex_operator_tools(toolkit: Toolkit) -> None:
    """Refuse a stateless Codex run whose operator tools the planner cannot reach.

    A stateless Codex turn exposes only the ``python`` MCP tool, and operator
    requests are deliberately absent from ``robo`` inside a cell. A robot that
    registers them gates motion or ``finish`` on an operator answer, so such a
    run could never complete. The refusal happens while the planner policy is
    assembled, which is after the robot services start and before any turn
    runs; the ``api`` planner reaches the same tools as top-level calls and
    keeps their results in the turn history instead.

    Args:
        toolkit: The policy toolkit the stateless Codex driver would mount.

    Raises:
        ValueError: If the toolkit exposes at least one operator-request tool.
    """
    unreachable = sorted(
        item.name for item in toolkit.list_tools() if item.name in OPERATOR_TOOLS
    )
    if not unreachable:
        return
    raise ValueError(
        "codex --policy-mode stateless exposes only the python tool, so this "
        f"robot's operator tools ({', '.join(unreachable)}) are unreachable and "
        "the run could never finish; use --planner api, or run codex without "
        "--policy-mode stateless"
    )


def _format_exception(exc: Any) -> str | None:
    if exc is None:
        return None
    if isinstance(exc, Mapping):
        exc_type = str(exc.get("type") or "Exception")
        message = str(exc.get("message") or "").strip()
        header = f"{exc_type}: {message}" if message else exc_type
        tb = str(exc.get("traceback") or "").strip()
        return f"{header}\n{tb}" if tb else header
    text = str(exc).strip()
    return text or None


class StatelessCodePolicyTools(CodePolicyTools):
    """Enforce one Python cell per turn and emit CellRecord callbacks."""

    def __init__(
        self,
        toolkit: Toolkit,
        *,
        output_dir: Path,
        timeout_s: float = 120.0,
        max_calls: int = 100,
        include_images: bool = True,
        exclude_tools: Collection[str] = (),
        on_cell_record: Callable[[CellRecord], None] | None = None,
    ) -> None:
        super().__init__(
            toolkit,
            output_dir=output_dir,
            timeout_s=timeout_s,
            max_calls=max_calls,
            include_images=include_images,
            exclude_tools=exclude_tools,
        )
        self._turn: int = 0
        self._cells_in_turn: int = 0
        self._last_cell_record: CellRecord | None = None
        self._terminal_finish_result: dict[str, Any] | None = None
        self._on_cell_record = on_cell_record

    @property
    def timeout_s(self) -> float:
        """Return the wall-clock limit applied to each Python cell."""
        return self._timeout_s

    @property
    def turn(self) -> int:
        """Return the current stateless turn index."""
        return self._turn

    @property
    def cells_in_turn(self) -> int:
        """Return how many Python cells have been admitted in the current turn."""
        return self._cells_in_turn

    @property
    def last_cell_record(self) -> CellRecord | None:
        """Return the most recently recorded cell in the current turn."""
        return self._last_cell_record

    @property
    def finish_result(self) -> dict[str, Any] | None:
        """Return the latched terminal finish verdict, if any."""
        return self._terminal_finish_result

    def set_cell_callback(self, callback: Callable[[CellRecord], None] | None) -> None:
        """Attach or replace the callback invoked after each Python cell."""
        self._on_cell_record = callback

    def begin_turn(self, turn: int) -> None:
        """Reset per-turn cell tracking for a new stateless planner turn."""
        self._turn = turn
        self._cells_in_turn = 0
        self._last_cell_record = None

    def _before_python_cell(self, code: str) -> None:
        del code
        if self._terminal_finish_result is not None:
            raise CodePolicyCallLimitError(_FINISHED_ERROR)
        if self._cells_in_turn >= 1:
            raise CodePolicyCallLimitError(_ONE_CELL_ERROR)
        self._cells_in_turn += 1

    def _after_python_cell(
        self,
        code: str,
        result: dict[str, Any],
        verdict: dict[str, Any] | None,
    ) -> None:
        record = CellRecord(
            turn=self._turn,
            cell=int(result["cell"]),
            namespace_epoch=int(result.get("namespace_epoch", 0)),
            code=code,
            stdout=str(result.get("stdout", "")),
            stderr=str(result.get("stderr", "")),
            error=_format_exception(result.get("exception")),
            primitive_call_count=int(result.get("primitive_call_count", 0)),
            finished=bool(result.get("finished", verdict is not None)),
            interrupted=bool(result.get("interrupted", False)),
            timed_out=bool(result.get("timed_out", False)),
            namespace_reset=bool(result.get("namespace_reset", False)),
            last_tool_result=result.get("last_tool_result"),
        )
        self._last_cell_record = record
        if verdict is not None:
            self._terminal_finish_result = verdict
        if self._on_cell_record is not None:
            self._on_cell_record(record)

    def execute_tool(self, name: str, input_dict: dict[str, Any]) -> ToolResult:
        """Reject extra python cells cleanly before touching tool budget."""
        if name == "python" and (
            self._terminal_finish_result is not None or self._cells_in_turn >= 1
        ):
            message = (
                _ONE_CELL_ERROR
                if self._terminal_finish_result is None
                else _FINISHED_ERROR
            )
            return ToolResult(data={"error": message, "code": "cell_limit"})
        return super().execute_tool(name, input_dict)
