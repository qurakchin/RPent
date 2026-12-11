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

import threading
from collections.abc import Callable, Collection, Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from rpent.code_policy.toolkit import (
    OPERATOR_TOOLS,
    CodePolicyCallLimitError,
    CodePolicyTools,
)
from rpent.planner.stateless.history import CellRecord
from rpent.tools.base import ToolResult, tool
from rpent.tools.toolkit import Toolkit

_ONE_CELL_ERROR = "Only one python cell is allowed per turn in stateless mode"
_FINISHED_ERROR = "Task already finished; no further python cells allowed"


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


def _derive_stop_reason(
    result: Mapping[str, Any], verdict: dict[str, Any] | None
) -> str:
    if result.get("timed_out"):
        return "timed_out"
    if result.get("interrupted"):
        return "interrupted"
    if verdict is not None or result.get("finished"):
        return "finished"
    if result.get("exception") is not None:
        return "exception"
    return "completed"


class StatelessCodePolicyTools(CodePolicyTools):
    """Enforce one Python cell per turn, expose only ``python``, and emit ``CellRecord``."""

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
        excluded = set(exclude_tools) | set(OPERATOR_TOOLS)
        super().__init__(
            toolkit,
            output_dir=output_dir,
            timeout_s=timeout_s,
            max_calls=max_calls,
            include_images=include_images,
            exclude_tools=excluded,
        )
        self._turn_lock = threading.Lock()
        self._turn: int = 0
        self._cells_in_turn: int = 0
        self._cell_reserved: bool = False
        self._cell_recorded: bool = False
        self._last_cell_record: CellRecord | None = None
        self._terminal_finish_result: dict[str, Any] | None = None
        self._on_cell_record = on_cell_record

    @property
    def turn(self) -> int:
        """Return the current stateless turn index."""
        with self._turn_lock:
            return self._turn

    @property
    def cells_in_turn(self) -> int:
        """Return how many Python cells have been admitted in the current turn."""
        with self._turn_lock:
            return self._cells_in_turn

    @property
    def last_cell_record(self) -> CellRecord | None:
        """Return the most recently recorded cell in the current turn."""
        with self._turn_lock:
            return self._last_cell_record

    @property
    def finish_result(self) -> dict[str, Any] | None:
        """Return the latched terminal finish verdict, if any."""
        with self._turn_lock:
            return self._terminal_finish_result

    @property
    def namespace_epoch(self) -> int:
        """Return the persistent Python worker's monotonic namespace epoch."""
        return self._session.namespace_epoch

    @property
    def execution_limits(self) -> dict[str, Any]:
        """Return per-cell execution limits exposed to stateless prompts."""
        return {
            "timeout_s": float(self._timeout_s),
            "max_act_calls": self._max_calls,
        }

    def set_on_cell_record(self, callback: Callable[[CellRecord], None] | None) -> None:
        """Attach or replace the callback invoked after each Python cell."""
        with self._turn_lock:
            self._on_cell_record = callback

    set_cell_callback = set_on_cell_record

    def begin_turn(self, turn: int | None = None) -> None:
        """Reset per-turn cell tracking for a new stateless planner turn."""
        with self._turn_lock:
            self._turn = self._turn + 1 if turn is None else turn
            self._cells_in_turn = 0
            self._cell_reserved = False
            self._cell_recorded = False
            self._last_cell_record = None

    def _before_python_cell(self, code: str) -> None:
        del code
        with self._turn_lock:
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
        raw_calls = result.get("calls") or ()
        calls = tuple(deepcopy(call) for call in raw_calls)
        with self._turn_lock:
            turn = self._turn
            callback = self._on_cell_record
        record = CellRecord(
            cell_id=int(result["cell"]),
            turn=turn,
            code=code,
            epoch=int(result.get("namespace_epoch", self._session.namespace_epoch)),
            namespace_reset=bool(result.get("namespace_reset", False)),
            calls=calls,
            elapsed_s=float(result.get("elapsed_s", 0.0)),
            stop_reason=_derive_stop_reason(result, verdict),
            error=_format_exception(result.get("exception")),
            finished=bool(result.get("finished", verdict is not None)),
        )
        with self._turn_lock:
            self._last_cell_record = record
            self._cell_recorded = True
            if verdict is not None:
                self._terminal_finish_result = verdict
        if callback is not None:
            callback(record)

    @tool
    def python(self, code: str) -> ToolResult:
        """Execute Python with the robot API `robo` in a persistent session.

        Args:
            code: Python source. Prefer bounded loops with explicit feedback checks.
        """
        cell_before = self._session.cell
        with self._turn_lock:
            self._cell_recorded = False
        try:
            return super().python(code)
        except CodePolicyCallLimitError:
            raise
        except Exception as exc:
            current_cell = self._session.cell
            epoch = self._session.namespace_epoch
            calls = tuple(deepcopy(call) for call in self._cell_calls)
            record: CellRecord | None = None
            callback: Callable[[CellRecord], None] | None = None
            with self._turn_lock:
                self._cell_reserved = False
                if not self._cell_recorded:
                    turn = self._turn
                    callback = self._on_cell_record
                    cell_id = (
                        current_cell if current_cell > cell_before else cell_before + 1
                    )
                    record = CellRecord(
                        cell_id=cell_id,
                        turn=turn,
                        code=code,
                        epoch=epoch,
                        namespace_reset=False,
                        calls=calls,
                        elapsed_s=0.0,
                        stop_reason="error",
                        error=f"{type(exc).__name__}: {exc}",
                        finished=False,
                    )
                    self._last_cell_record = record
                    self._cell_recorded = True
            if record is not None and callback is not None:
                callback(record)
            raise

    def execute_tool(self, name: str, input_dict: dict[str, Any]) -> ToolResult:
        """Reject extra or concurrent python cells cleanly before touching tool budget."""
        if name != "python":
            return super().execute_tool(name, input_dict)

        python_tool = self._tools.get("python")
        if python_tool is not None:
            try:
                python_tool.args_schema.model_validate(input_dict, strict=True)
            except ValidationError:
                return super().execute_tool(name, input_dict)

        with self._turn_lock:
            if self._terminal_finish_result is not None:
                return ToolResult(data={"error": _FINISHED_ERROR, "code": "cell_limit"})
            if self._cells_in_turn >= 1 or self._cell_reserved:
                return ToolResult(data={"error": _ONE_CELL_ERROR, "code": "cell_limit"})
            self._cell_reserved = True

        try:
            return super().execute_tool(name, input_dict)
        finally:
            with self._turn_lock:
                self._cell_reserved = False
