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
from collections.abc import Collection, Mapping
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from rpent.code_policy.runtime import CodeSession
from rpent.code_policy.toolkit import (
    OPERATOR_TOOLS,
    CodePolicyCallLimitError,
    CodePolicyTools,
)
from rpent.planner.stateless.contracts import (
    DEFAULT_STATELESS_CODE_MAX_CALLS,
    DEFAULT_STATELESS_CODE_TIMEOUT_S,
)
from rpent.planner.stateless.contracts import validate_program as validate_program
from rpent.planner.stateless.history import CellRecord
from rpent.tools.base import ToolResult, finish_payload, tool
from rpent.tools.toolkit import ToolCancelled, Toolkit, ToolLimitExceeded
from rpent.utils.logging import get_logger

logger = get_logger("stateless.policy_tools")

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


def _is_act_call_limit_exception(exc: Any) -> bool:
    if isinstance(exc, CodePolicyCallLimitError):
        return True
    if isinstance(exc, Mapping):
        exc_type = str(exc.get("type") or "")
        message = str(exc.get("message") or "")
        if exc_type == "CodePolicyCallLimitError":
            return True
        return (
            "CodePolicyCallLimitError" in message or "act_call_limit_reached" in message
        )
    text = str(exc)
    return "CodePolicyCallLimitError" in text or "act_call_limit_reached" in text


def _derive_stop_reason(
    result: Mapping[str, Any],
    verdict: dict[str, Any] | None,
    *,
    act_call_limit_reached: bool = False,
) -> str:
    if result.get("timed_out"):
        return "timed_out"
    if result.get("interrupted"):
        return "interrupted"
    if verdict is not None or result.get("finished"):
        return "finished"
    exc = result.get("exception")
    if exc is not None:
        if _is_act_call_limit_exception(exc):
            return "act_call_limit"
        return "exception"
    if act_call_limit_reached:
        return "act_call_limit"
    return "completed"


class StatelessCodePolicyTools(CodePolicyTools):
    """Enforce one Python cell per turn, expose only ``python``, and emit ``CellRecord``."""

    def __init__(
        self,
        toolkit: Toolkit,
        *,
        output_dir: Path,
        timeout_s: float = DEFAULT_STATELESS_CODE_TIMEOUT_S,
        max_calls: int = DEFAULT_STATELESS_CODE_MAX_CALLS,
        include_images: bool = True,
        exclude_tools: Collection[str] = ("observe",),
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
        self._execution_uncertain: bool = False
        self._worker_unreaped: bool = False
        self._act_call_limit_reached: bool = False

    @property
    def worker_unreaped(self) -> bool:
        """Return whether a cancelled cell worker failed to exit cleanly."""
        with self._turn_lock:
            return self._worker_unreaped

    def operator_tool_names(self) -> tuple[str, ...]:
        """Return sorted names of operator tools registered on the wrapped toolkit."""
        return tuple(
            sorted(
                item.name
                for item in self._toolkit.list_tools()
                if item.name in OPERATOR_TOOLS
            )
        )

    def operator_tools(self) -> list[Any]:
        """Return Tool declarations from the wrapped toolkit for available operator tools."""
        by_name = {
            item.name: item
            for item in self._toolkit.list_tools()
            if item.name in OPERATOR_TOOLS
        }
        return [by_name[name] for name in sorted(by_name)]

    def execute_operator_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        """Validate and execute one operator tool directly on the wrapped toolkit."""
        if name not in OPERATOR_TOOLS:
            raise ValueError(f"{name!r} is not an operator tool")
        declaration = self._underlying_tool(name)
        if declaration is None:
            raise ValueError(
                f"Operator tool {name!r} is not registered on the wrapped toolkit"
            )
        input_dict = dict(arguments)
        try:
            declaration.args_schema.model_validate(input_dict, strict=True)
        except ValidationError:
            return self._toolkit.execute_tool(name, input_dict)
        try:
            with self.tool_operation(readonly=False, count_tool_call=False):
                self.raise_if_cancelled()
                result = self._toolkit.execute_tool(name, input_dict)
        except ToolLimitExceeded as exc:
            return ToolResult(data={"error": str(exc), "code": "tool_limit"})
        except ToolCancelled as exc:
            return ToolResult(
                data={
                    "error": str(exc),
                    "code": "tool_cancelled",
                    "interrupted": True,
                }
            )
        verdict = finish_payload(name, result.data)
        if verdict is not None:
            with self._turn_lock:
                if self._terminal_finish_result is None:
                    self._terminal_finish_result = verdict
        return result if self._include_images else replace(result, images=[])

    def mark_worker_unreaped(self) -> None:
        """Record that an active cell worker did not exit cleanly so close() skips blocking."""
        with self._turn_lock:
            self._worker_unreaped = True

    def close(self) -> None:
        """Close the policy tools, using bounded teardown if a worker was flagged unreaped."""
        with self._turn_lock:
            unreaped = self._worker_unreaped
        if unreaped:
            logger.warning(
                "Cell worker did not exit cleanly; performing bounded session close "
                "without waiting for active calls"
            )
            self._scheduler.cancel(close=True)
            try:
                if isinstance(self._session, CodeSession):
                    self._session.close(timeout_s=0.5)
                else:
                    self._session.close()
            except Exception:
                logger.warning(
                    "CodeSession.close() raised while cleaning up an unreaped worker",
                    exc_info=True,
                )
            finally:
                self._toolkit.resume_calls()
            return
        super().close()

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

    @property
    def execution_uncertain(self) -> bool:
        """Return whether a non-readonly robot call failed or was interrupted."""
        with self._turn_lock:
            return self._execution_uncertain or (
                getattr(self, "_cancel_error", None) is not None
            )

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
            self._act_call_limit_reached = False

    def _dispatch(self, name: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return super()._dispatch(name, arguments)
        except CodePolicyCallLimitError:
            with self._turn_lock:
                self._act_call_limit_reached = True
            raise

    def _after_python_cell(
        self,
        code: str,
        result: dict[str, Any],
        verdict: dict[str, Any] | None,
    ) -> None:
        raw_calls = result.get("calls")
        if raw_calls is None:
            raw_calls = self._snapshot_cell_calls()
        calls = tuple(deepcopy(call) for call in raw_calls)
        with self._turn_lock:
            turn = self._turn
            act_call_limit_reached = self._act_call_limit_reached
            if getattr(self, "_cancel_error", None) is not None:
                self._execution_uncertain = True
        record = CellRecord(
            cell_id=int(result["cell"]),
            turn=turn,
            code=code,
            epoch=int(result.get("namespace_epoch", self._session.namespace_epoch)),
            namespace_reset=bool(result.get("namespace_reset", False)),
            calls=calls,
            elapsed_s=float(result.get("elapsed_s", 0.0)),
            stop_reason=_derive_stop_reason(
                result, verdict, act_call_limit_reached=act_call_limit_reached
            ),
            stop_source=result.get("stop_source"),
            error=_format_exception(result.get("exception")),
            finished=bool(result.get("finished", verdict is not None)),
        )
        with self._turn_lock:
            self._last_cell_record = record
            self._cell_recorded = True
            if verdict is not None:
                self._terminal_finish_result = verdict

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
            calls = tuple(deepcopy(call) for call in self._snapshot_cell_calls())
            with self._turn_lock:
                self._cell_reserved = False
                if current_cell > cell_before or calls:
                    self._execution_uncertain = True
                if not self._cell_recorded:
                    turn = self._turn
                    cell_id = (
                        current_cell if current_cell > cell_before else cell_before + 1
                    )
                    self._last_cell_record = CellRecord(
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
                    self._cell_recorded = True
            raise

    def _terminal_episode_status(self) -> str | None:
        try:
            state = self._toolkit.state
        except RuntimeError:
            return None
        if state is None:
            return None
        latest_fn = getattr(state, "latest_record", None)
        record = latest_fn() if callable(latest_fn) else None
        if record is None:
            return None
        if getattr(record, "terminated", False):
            return "terminated"
        if getattr(record, "truncated", False):
            return "truncated"
        return None

    def _uncertain_on_error(self, name: str) -> bool:
        declaration = self._declarations.get(name)
        if declaration is None:
            return True
        explicit = getattr(declaration, "uncertain_on_error", None)
        if explicit is not None:
            return bool(explicit)
        return not bool(declaration.readonly)

    def _execute_robot_call(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        declaration = self._declarations.get(name)
        is_readonly = bool(declaration.readonly) if declaration is not None else False
        if not is_readonly and name != "finish" and name not in OPERATOR_TOOLS:
            terminal_status = self._terminal_episode_status()
            if terminal_status is not None:
                hint = (
                    "Episode already terminated; inspect the final state/observation "
                    "and call robo.finish(status='success' or 'failure', ...) accordingly."
                    if terminal_status == "terminated"
                    else "Call robo.finish(status='failure', ...) to complete the task."
                )
                return ToolResult(
                    data={
                        "error": (
                            f"Episode already {terminal_status}; cannot call '{name}'."
                        ),
                        "terminated": terminal_status == "terminated",
                        "truncated": terminal_status == "truncated",
                        "hint": hint,
                    }
                )
        uncertain_on_error = self._uncertain_on_error(name)
        try:
            result = super()._execute_robot_call(name, arguments)
        except BaseException:
            if uncertain_on_error:
                with self._turn_lock:
                    self._execution_uncertain = True
            raise
        if result.execution_uncertain or (
            uncertain_on_error
            and (
                bool(result.data.get("interrupted"))
                or result.data.get("code") == "tool_cancelled"
                or getattr(self, "_cancel_error", None) is not None
            )
        ):
            with self._turn_lock:
                self._execution_uncertain = True
        return result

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
            result = super().execute_tool(name, input_dict)
            if result.execution_uncertain:
                with self._turn_lock:
                    self._execution_uncertain = True
            return result
        finally:
            with self._turn_lock:
                self._cell_reserved = False


def reject_stateless_codex_operator_tools(
    policy_tools: StatelessCodePolicyTools,
) -> None:
    """Fail fast when stateless Codex is paired with interactive operator tools."""
    names = policy_tools.operator_tool_names()
    if names:
        joined = ", ".join(names)
        raise ValueError(
            f"Stateless Codex planner does not support operator tools ({joined}); "
            "use --planner api instead."
        )
