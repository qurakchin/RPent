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

"""Planner tools for a Python session borrowing an existing robot toolkit."""

from __future__ import annotations

import enum
import json
import math
import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from rpent.code_policy.runtime import (
    CellAbort,
    CellBudgetExceeded,
    CodeSession,
)
from rpent.session import Payload
from rpent.session.env_capture import ToolCallCapture, current_tool_call
from rpent.tools.base import Tool, ToolResult, error_payload, finish_payload, tool
from rpent.tools.toolkit import (
    DEFAULT_DRAIN_TIMEOUT_S,
    ToolCancelled,
    Toolkit,
    ToolLimitExceeded,
    ToolRuntime,
    ToolTimeout,
    validation_error,
)
from rpent.utils.logging import get_logger

logger = get_logger("code_policy")

MEMORY_TOOLS = frozenset({"read_text_file", "write_text_file", "list_dir"})
# Operator requests wait for a person, which can outlast a cell's time limit.
OPERATOR_TOOLS = frozenset({"request_scene_reset", "request_operator_verdict"})
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 16 * 1024 * 1024


class _Stop(enum.Enum):
    NONE = "none"
    INTERNAL = "internal"
    EXTERNAL = "external"


class CodePolicyTools:
    """Expose code execution without taking ownership of the robot toolkit.

    Python cells and operator requests are serialized through a composed
    :class:`ToolRuntime`. Robot calls acquire only the underlying toolkit's
    scheduler, so each primitive retains its own validation, observation
    capture, and cancellation semantics. A worker timeout or crash resumes
    automatically once the robot drains; an external stop waits for
    ``resume_calls``.

    Tool declarations are snapshotted when this object is constructed: later
    ``add_tool`` calls on the borrowed robot toolkit are neither exposed through
    ``robo`` nor rechecked for collisions with the ``python`` name.

    ``_cancel_error`` is a safety latch: if stopping the borrowed robot raises,
    the first error is retained permanently and later resumes fail rather than
    clearing a stop whose physical effect is unknown.
    """

    def __init__(
        self,
        toolkit: Toolkit,
        *,
        output_dir: Path,
        timeout_s: float = 120.0,
        max_calls: int = 100,
        include_images: bool = True,
        drain_timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S,
    ) -> None:
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("code timeout must be finite and positive")
        if type(max_calls) is not int or max_calls <= 0:
            raise ValueError("code call budget must be a positive integer")
        self._robot = toolkit
        self._declarations = {
            item.name: item
            for item in toolkit.list_tools()
            if item.name not in MEMORY_TOOLS
        }
        if "python" in self._declarations:
            raise ValueError("Robot tools conflict with the code-policy API")
        self._include_images = include_images
        self._timeout_s = timeout_s
        self._max_calls = max_calls
        self._output_dir = Path(output_dir) / "code_policy"
        self._output_dir.mkdir(parents=True, exist_ok=True)
        self._stop = _Stop.NONE
        self._cancel_error: Exception | None = None
        self._calls = 0
        self._images: list[bytes] = []
        self._last_result: dict[str, Any] | None = None
        self._finish_result: dict[str, Any] | None = None
        self._cell_deadline = time.monotonic()
        self._runtime = ToolRuntime(
            host=None,
            capture_observations=False,
            action_model_available=True,
            drain_timeout_s=drain_timeout_s,
        )
        self._runtime.add_tool(self.python)
        for declaration in self._declarations.values():
            if declaration.name in OPERATOR_TOOLS:
                self._runtime.add_tool(replace(declaration, readonly=False))
        self._session = CodeSession(
            tools=[item.name for item in self.robot_tools()],
            dispatch=self._dispatch,
            workspace=self._output_dir,
            on_interrupt=self._stop_robot,
            drain_timeout_s=drain_timeout_s,
        )

    @property
    def scheduler(self):
        """Expose the code-policy scheduler for lifecycle synchronization."""
        return self._runtime.scheduler

    @property
    def state(self):
        """Return the borrowed toolkit's environment state."""
        return self._robot.state

    @property
    def tool_calls_used(self) -> int:
        """Return admitted top-level policy calls."""
        return self._runtime.tool_calls_used

    @property
    def tool_limit_reached(self) -> bool:
        """Whether the configured task call budget has been exhausted."""
        return self._runtime.tool_limit_reached

    def robot_tools(self) -> tuple[Tool, ...]:
        """Return the original declarations available through the Python proxy."""
        return tuple(
            item
            for item in self._declarations.values()
            if item.name not in OPERATOR_TOOLS
        )

    def list_tools(self) -> tuple[Tool, ...]:
        """Return published planner declarations."""
        return self._runtime.list_tools()

    def set_tool_budget(self, limit: int | None) -> None:
        """Start a task's budget, or clear its limit with None after cleanup."""
        self._runtime.set_tool_budget(limit)

    def wait_for_calls(self, *, timeout_s: float | None = None) -> None:
        """Wait until admitted and queued calls finish or raise on timeout."""
        self._runtime.wait_for_calls(timeout_s=timeout_s)

    def tool_operation(self, *, readonly: bool):
        """Schedule an adapter-owned tool under the same budget and cancellation."""
        return self._runtime.tool_operation(readonly=readonly)

    def raise_if_cancelled(self) -> None:
        """Raise at a safe cancellation boundary for active policy calls."""
        self._runtime.raise_if_cancelled()

    @tool
    def python(self, code: str) -> ToolResult:
        """Execute Python with the robot API `robo` in a persistent session.

        Args:
            code: Python source. Prefer bounded loops with explicit feedback checks.
        """
        self._calls = 0
        self._images = []
        self._last_result = None
        self._finish_result = None
        self._cell_deadline = time.monotonic() + self._timeout_s
        cell_result = self._session.execute(code, timeout_s=self._timeout_s)
        verdict = None if cell_result.interrupted else self._finish_result
        self._finish_result = verdict
        result = cell_result.to_dict()
        result.update(
            primitive_call_count=self._calls,
            last_tool_result=self._last_result,
            finished=verdict is not None,
        )
        result_path = self._output_dir / f"cell_{cell_result.cell:06d}.json"
        temporary = result_path.with_name(f".{result_path.name}.tmp")
        try:
            temporary.write_text(
                json.dumps(result, indent=2, ensure_ascii=False, default=str) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary, result_path)
        finally:
            temporary.unlink(missing_ok=True)
        if verdict is not None:
            # Planners end on the finish payload; later cells are rejected.
            self.scheduler.cancel(close=True)
            return ToolResult(data=verdict, images=self._images)
        return ToolResult(data=result, images=self._images)

    def execute_tool(
        self,
        name: str,
        input_dict: dict[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> ToolResult:
        """Dispatch policy tools and recover an interrupted Python session."""
        if name in OPERATOR_TOOLS and self._runtime.has_tool(name):
            return self._execute_operator_tool(name, input_dict)
        result = self._runtime.execute_tool(
            name, input_dict, timeout_s=timeout_s
        )
        if name == "python" and result.data.get("namespace_reset"):
            # Resume only after the runtime has released the active cell.
            self._resume(external=False)
        return result

    def _append_call_entry(self, entry: dict[str, Any]) -> None:
        with (self._output_dir / "calls.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")

    def _execute_operator_tool(
        self, name: str, input_dict: dict[str, Any]
    ) -> ToolResult:
        started = time.perf_counter()
        entry: dict[str, Any] = {
            "kind": "operator",
            "cell": self._session.cell,
            "call": self._calls,
            "tool": name,
            "arguments": input_dict,
        }
        try:
            tool = self._runtime.get_tool(name)
            try:
                tool.args_schema.model_validate(input_dict, strict=True)
            except ValidationError as exc:
                result = validation_error(name, exc)
            else:
                try:
                    with self._runtime.tool_operation(readonly=False):
                        self._runtime.raise_if_cancelled()
                        result = self._robot.execute_tool(name, input_dict)
                except ToolTimeout as exc:
                    result = ToolResult(
                        data=error_payload("tool_timeout", str(exc))
                    )
                except ToolLimitExceeded as exc:
                    result = ToolResult(
                        data=error_payload("tool_limit", str(exc))
                    )
                except ToolCancelled as exc:
                    result = ToolResult(
                        data=error_payload(
                            "tool_cancelled", str(exc), interrupted=True
                        )
                    )
            entry["result"] = result.to_dict()
            return result if self._include_images else replace(result, images=[])
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            entry["elapsed_s"] = time.perf_counter() - started
            self._append_call_entry(entry)

    def _dispatch(
        self, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any] | None:
        with self.scheduler.condition:
            if self.scheduler.paused or self.scheduler.closed:
                raise CellAbort("Code-policy execution was cancelled")
        if name not in self._declarations:
            raise CellAbort(f"Unregistered code-policy tool: {name}")
        if name in OPERATOR_TOOLS:
            raise CellAbort(f"Operator tool {name!r} is not available through robo")
        if not self._declarations[name].readonly:
            self._images = []
        if self._calls >= self._max_calls:
            raise CellBudgetExceeded("Primitive call budget exhausted for this cell")
        self._calls += 1
        started = time.perf_counter()
        entry: dict[str, Any] = {
            "kind": "primitive",
            "cell": self._session.cell,
            "call": self._calls,
            "tool": name,
            "arguments": arguments,
        }
        try:
            remaining = self._cell_deadline - time.monotonic()
            result = self._execute_robot_call(
                name, arguments, timeout_s=max(remaining, 0.001)
            )
            self._last_result = result.to_dict()
            if verdict := finish_payload(name, result.data, is_error=result.is_error):
                self._finish_result = verdict
            entry["result"] = self._last_result
            if self._include_images and result.images:
                images = []
                size = 0
                for image in result.images[:MAX_IMAGES]:
                    if size + len(image) > MAX_IMAGE_BYTES:
                        break
                    images.append(image)
                    size += len(image)
                self._images = images
            if result.data.get("interrupted"):
                with self.scheduler.condition:
                    # A robot-side stop is external unless this toolkit paused.
                    if not self.scheduler.paused:
                        self._stop = _Stop.EXTERNAL
                self._session.cancel()
            return None if self._finish_result is not None else self._last_result
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            entry["elapsed_s"] = time.perf_counter() - started
            self._append_call_entry(entry)

    def _execute_robot_call(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> ToolResult:
        parent = current_tool_call.get()
        if parent is None:
            return self._robot.execute_tool(
                name, arguments, timeout_s=timeout_s
            )

        state = parent.state
        child = ToolCallCapture(
            state,
            state.register_tool_call(
                planner_id=None,
                name=name,
                origin="program",
                arguments=Payload(
                    "rpent.tool_args", arguments, completeness="complete"
                ),
                source_ids={"rpent.parent_tool_call_id": parent.tool_call_id},
            ),
        )
        with child.bind():
            try:
                result = self._robot.execute_tool(
                    name, arguments, timeout_s=timeout_s
                )
            except BaseException as exc:
                if not child.finished:
                    child.finish("failed", f"{type(exc).__name__}: {exc}")
                raise
            if not child.finished:
                child.finish("not_executed", str(result.data.get("error", "")))
            state.update_tool_call(
                child.tool_call_id,
                feedback=Payload(
                    "rpent.tool_result", result.to_dict(), completeness="complete"
                ),
            )
            return result

    def _stop_robot(self) -> None:
        """Pause admission and drain the robot once per worker interruption."""
        with self.scheduler.condition:
            if self._stop is _Stop.NONE:
                self._stop = _Stop.INTERNAL
            self.scheduler.cancel()
        try:
            self._robot.cancel_active_and_wait()
        except Exception as exc:
            if self._cancel_error is None:
                self._cancel_error = exc

    def cancel_active_and_wait(self) -> None:
        """Stop Python and drain its callbacks and underlying physical operations."""
        with self.scheduler.condition:
            self._stop = _Stop.EXTERNAL
        self._session.cancel()
        try:
            self._runtime.cancel_active_and_wait()
        except BaseException:
            if self._cancel_error is not None:
                raise RuntimeError(
                    "Code-policy robot cancellation failed"
                ) from self._cancel_error
            raise
        if self._cancel_error is not None:
            raise RuntimeError("Code-policy robot cancellation failed") from (
                self._cancel_error
            )

    def resume_calls(self) -> None:
        """Resume a drained session; an interrupted worker gets a fresh namespace."""
        self._resume(external=True)

    def _resume(self, *, external: bool) -> None:
        with self.scheduler.condition:
            if (
                self._stop is _Stop.NONE
                or self.scheduler.closed
                or (self._stop is _Stop.EXTERNAL and not external)
            ):
                return
            if self._cancel_error is not None:
                raise RuntimeError(
                    "Code-policy robot cancellation failed"
                ) from self._cancel_error
            if self.scheduler.active or self.scheduler.pending:
                raise RuntimeError(
                    "Cannot resume while code-policy calls are active"
                )
        with self._robot.scheduler.condition:
            if self._robot.scheduler.active or self._robot.scheduler.pending:
                raise RuntimeError("Cannot resume while robot calls are active")
        self._session.resume()
        self._robot.resume_calls()
        self._runtime.resume_calls()
        with self.scheduler.condition:
            self._stop = _Stop.NONE

    def close(self) -> None:
        """Release code resources, leaving robot finalization to the run owner."""
        self.scheduler.cancel(close=True)
        error: BaseException | None = None
        try:
            self.cancel_active_and_wait()
        except BaseException as exc:
            error = exc
        try:
            self._session.close()
        except BaseException as exc:
            if error is None:
                error = exc
            else:
                logger.exception("Failed to close the code-policy session")
        try:
            # The original toolkit remains available to operator verdict/recipe hooks.
            self._robot.resume_calls()
        except Exception:
            logger.exception(
                "Failed to resume the borrowed robot toolkit during close"
            )
        if error is not None:
            raise error
