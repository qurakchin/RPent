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

import inspect
import json
import math
import time
from collections.abc import Collection
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from rpent.code_policy.runtime import CodeSession
from rpent.dashboard.events import NullDashboardEventSink
from rpent.session import Payload
from rpent.session.env_capture import ToolCallCapture, current_tool_call
from rpent.tools.base import Tool, ToolResult, finish_payload, tool
from rpent.tools.toolkit import ToolCancelled, Toolkit, ToolLimitExceeded

MEMORY_TOOLS = frozenset({"read_text_file", "write_text_file", "list_dir"})
# Operator requests wait for a person, which can outlast a cell's time limit.
OPERATOR_TOOLS = frozenset({"request_scene_reset", "request_operator_verdict"})
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 16 * 1024 * 1024


def _accepts_timeout_s(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return "timeout_s" in sig.parameters or any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in sig.parameters.values()
    )


class CodePolicyCallLimitError(RuntimeError):
    """Raised when a subclass rejects an extra Python cell in the current turn."""


class CodePolicyTools(Toolkit):
    """Expose code execution without taking ownership of the robot toolkit.

    Python cells and operator requests are serialized at this boundary. Robot
    calls acquire only the underlying toolkit's scheduler, so each primitive
    retains its own validation, observation capture and cancellation semantics.
    A worker timeout or crash resumes automatically once the robot drains; an
    external stop waits for ``resume_calls``.
    """

    # The borrowed toolkit captures observations for each robot call.
    _capture_observations = False

    def __init__(
        self,
        toolkit: Toolkit,
        *,
        output_dir: Path,
        timeout_s: float = 120.0,
        max_calls: int = 100,
        include_images: bool = True,
        exclude_tools: Collection[str] = (),
    ) -> None:
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("code timeout must be finite and positive")
        if type(max_calls) is not int or max_calls <= 0:
            raise ValueError("code call budget must be a positive integer")
        self._toolkit = toolkit
        excluded = MEMORY_TOOLS | frozenset(exclude_tools)
        self._declarations = {
            item.name: item
            for item in toolkit.list_tools()
            if item.name not in excluded
        }
        if "python" in self._declarations:
            raise ValueError("Robot tools conflict with the code-policy API")
        self._include_images = include_images
        self._timeout_s = timeout_s
        self._max_calls = max_calls
        self._output_dir = Path(output_dir) / "code_policy"
        self._output_dir.mkdir(parents=True, exist_ok=True)
        self._stop: Literal["internal", "external"] | None = None
        self._cancel_error: Exception | None = None
        self._calls = 0
        self._cell_calls: list[dict[str, Any]] = []
        self._images: list[bytes] = []
        self._last_result: dict[str, Any] | None = None
        self._finish_result: dict[str, Any] | None = None
        super().__init__(
            dashboard_events=NullDashboardEventSink(),
            state=toolkit.state,
            memory=None,
        )
        self._session = CodeSession(
            tools=[item.name for item in self.robot_tools()],
            dispatch=self._dispatch,
            workspace=self._output_dir,
            on_interrupt=self._stop_robot,
        )

    def _register_common_tools(self) -> None:
        self.add_tool(self.python)
        for declaration in self._declarations.values():
            if declaration.name in OPERATOR_TOOLS:
                self.add_tool(replace(declaration, readonly=False))

    def robot_tools(self) -> tuple[Tool, ...]:
        """Return the original declarations available through the Python proxy."""
        return tuple(
            item
            for item in self._declarations.values()
            if item.name not in OPERATOR_TOOLS
        )

    def _underlying_tool(self, name: str) -> Tool | None:
        tools_map = getattr(self._toolkit, "_tools", None)
        if isinstance(tools_map, dict):
            return tools_map.get(name)
        for item in self._toolkit.list_tools():
            if item.name == name:
                return item
        return None

    def has_underlying_tool(self, name: str) -> bool:
        """Return whether the underlying robot toolkit registers ``name``."""
        return self._underlying_tool(name) is not None

    def execute_host_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        """Execute a host-side tool on the underlying toolkit without exposing it to the planner."""
        declaration = self._underlying_tool(name)
        if declaration is None:
            return ToolResult(data={"error": f"unknown tool: {name}"})
        try:
            operation = self._scheduler.acquire(
                readonly=bool(declaration.readonly),
                count_tool_call=False,
            )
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
        try:
            self.raise_if_cancelled()
            return self._toolkit.execute_tool(name, dict(arguments))
        except ToolCancelled as exc:
            return ToolResult(
                data={
                    "error": str(exc),
                    "code": "tool_cancelled",
                    "interrupted": True,
                }
            )
        finally:
            self._scheduler.release(operation)

    def _before_python_cell(self, code: str) -> None:
        """Hook invoked before executing a Python cell."""

    def _after_python_cell(
        self,
        code: str,
        result: dict[str, Any],
        verdict: dict[str, Any] | None,
    ) -> None:
        """Hook invoked after persisting a Python cell result."""

    @tool
    def python(self, code: str) -> ToolResult:
        """Execute Python with the robot API `robo` in a persistent session.

        Args:
            code: Python source. Prefer bounded loops with explicit feedback checks.
        """
        self._before_python_cell(code)
        self._calls = 0
        with self._scheduler.condition:
            self._cell_calls = []
        self._images = []
        self._last_result = None
        self._finish_result = None
        started = time.perf_counter()
        result = self._session.execute(code, timeout_s=self._timeout_s)
        with self._scheduler.condition:
            stop_source = self._stop
        elapsed_s = float(result.get("elapsed_s", time.perf_counter() - started))
        verdict = None if result["interrupted"] else self._finish_result
        self._finish_result = verdict
        result.update(
            primitive_call_count=self._calls,
            elapsed_s=elapsed_s,
            last_tool_result=self._last_result,
            finished=verdict is not None,
            stop_source=stop_source,
        )
        result_path = self._output_dir / f"cell_{result['cell']:06d}.json"
        result_path.write_text(
            json.dumps(result, indent=2, ensure_ascii=False, default=str) + "\n",
            encoding="utf-8",
        )
        self._after_python_cell(code, result, verdict)
        if verdict is not None:
            # Planners end on the finish payload; later cells are rejected.
            self._scheduler.cancel(close=True)
            return ToolResult(data=verdict, images=self._images)
        return ToolResult(data=result, images=self._images)

    def execute_tool(self, name: str, input_dict: dict[str, Any]) -> ToolResult:
        """Use Toolkit dispatch, then recover an interrupted Python session."""
        if name in OPERATOR_TOOLS and name in self._tools:
            return self._execute_operator_tool(name, input_dict)
        result = super().execute_tool(name, input_dict)
        if name == "python" and result.data.get("namespace_reset"):
            # Resume only after Toolkit has released the active cell.
            self._resume(external=False)
        return result

    def _execute_operator_tool(
        self, name: str, input_dict: dict[str, Any]
    ) -> ToolResult:
        try:
            self._tools[name].args_schema.model_validate(input_dict, strict=True)
        except ValidationError:
            return self._toolkit.execute_tool(name, input_dict)
        try:
            with self.tool_operation(readonly=False):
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
        return result if self._include_images else replace(result, images=[])

    def _dispatch(self, name: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
        with self._scheduler.condition:
            if self._scheduler.paused or self._scheduler.closed:
                raise RuntimeError("Code-policy execution was cancelled")
        if not self._declarations[name].readonly:
            self._images = []
        if self._calls >= self._max_calls:
            raise CodePolicyCallLimitError(
                "Primitive call budget exhausted for this cell"
            )
        self._calls += 1
        started = time.perf_counter()
        entry: dict[str, Any] = {
            "cell": self._session.cell,
            "call": self._calls,
            "tool": name,
            "arguments": arguments,
        }
        try:
            result = self._execute_robot_call(name, arguments)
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
                with self._scheduler.condition:
                    # A robot-side stop is external unless this toolkit paused.
                    if not self._scheduler.paused:
                        self._stop = "external"
                self._session.cancel()
            return None if self._finish_result is not None else self._last_result
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            entry["elapsed_s"] = time.perf_counter() - started
            with self._scheduler.condition:
                self._cell_calls.append(entry)
            with (self._output_dir / "calls.jsonl").open("a", encoding="utf-8") as file:
                file.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")

    def _snapshot_cell_calls(self) -> list[dict[str, Any]]:
        """Return a thread-safe shallow snapshot of calls recorded for the active cell."""
        with self._scheduler.condition:
            return list(self._cell_calls)

    def _execute_robot_call(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        parent = current_tool_call.get()
        if parent is None:
            return self._toolkit.execute_tool(name, arguments)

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
                result = self._toolkit.execute_tool(name, arguments)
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
        with self._scheduler.condition:
            self._stop = self._stop or "internal"
            self._scheduler.cancel()
        try:
            self._toolkit.cancel_active_and_wait()
        except Exception as exc:
            self._cancel_error = exc

    def cancel_active_and_wait(self, timeout_s: float | None = 5.0) -> bool:
        """Stop Python and drain its callbacks and underlying physical operations."""
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        with self._scheduler.condition:
            self._stop = "external"
        if isinstance(self._session, CodeSession):
            session_drained = self._session.cancel(drain_timeout_s=timeout_s)
        else:
            raw_drained = self._session.cancel()
            session_drained = True if raw_drained is None else bool(raw_drained)
        calls = self._scheduler.cancel()
        remaining = (
            None if deadline is None else max(0.0, deadline - time.monotonic())
        )
        drained = self._scheduler.wait(calls, timeout_s=remaining)
        if self._cancel_error is not None:
            raise RuntimeError("Code-policy robot cancellation failed") from (
                self._cancel_error
            )
        return session_drained and drained

    def resume_calls(self, timeout_s: float | None = None) -> bool:
        """Resume a drained session; an interrupted worker gets a fresh namespace."""
        return self._resume(external=True, timeout_s=timeout_s)

    def _resume(self, *, external: bool, timeout_s: float | None = None) -> bool:
        if timeout_s is not None:
            deadline: float | None = time.monotonic() + timeout_s
            if not self._scheduler.wait(timeout_s=timeout_s):
                return False
        else:
            deadline = None
            self.wait_for_calls()
        with self._scheduler.condition:
            if self._scheduler.closed:
                return False
            if self._stop is None or (self._stop == "external" and not external):
                return self._stop is None
            if self._cancel_error is not None:
                raise RuntimeError("Robot cancellation failed") from self._cancel_error
            self._session.resume()
            if self._cancel_error is not None:
                raise RuntimeError("Robot cancellation failed") from self._cancel_error
            if deadline is not None:
                remaining = max(0.0, deadline - time.monotonic())
                if _accepts_timeout_s(self._toolkit.resume_calls):
                    resumed = self._toolkit.resume_calls(timeout_s=remaining)
                    if resumed is False:
                        return False
                else:
                    self._toolkit.resume_calls()
            else:
                self._toolkit.resume_calls()
            super().resume_calls()
            self._stop = None
            return True

    def close(self) -> None:
        """Release code resources, leaving robot finalization to the run owner."""
        self._scheduler.cancel(close=True)
        try:
            self.cancel_active_and_wait()
        finally:
            self._session.close()
        # The original toolkit remains available to operator verdict/recipe hooks.
        self._toolkit.resume_calls()
