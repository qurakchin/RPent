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

"""Tool scheduling, dispatch, and the agent-facing toolkit container.

``ToolRuntime`` owns registration, admission, cancellation, budget accounting,
observation capture, and result serialization. :class:`Toolkit` combines a
runtime with a session state and an environment binding. Code-policy tools
compose a runtime directly instead of inheriting ``Toolkit``.
"""

from __future__ import annotations

import json
import math
import threading
import time
import traceback
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from rpent.dashboard.events import DashboardEventSink, StepRecordEvent
from rpent.session import Payload
from rpent.session.env_capture import current_tool_call
from rpent.tools.base import Tool, ToolResult, error_payload, iter_tools
from rpent.utils.logging import get_logger
from rpent.utils.templates import substitute

logger = get_logger("toolkit")

DEFAULT_DRAIN_TIMEOUT_S = 30.0

if TYPE_CHECKING:
    from rpent.memory.manager import MemoryManager
    from rpent.session import EnvState, StepRecord
    from rpent.utils.mcp_servers import McpServerSpec


@dataclass(eq=False)
class ToolOperation:
    """One admitted or queued tool call tracked by :class:`ToolScheduler`."""

    readonly: bool
    _condition: threading.Condition
    deadline: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    _cancel_callbacks: list[Callable[[], None]] = field(default_factory=list)
    done: bool = False

    def on_cancel(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a cancellation hook, invoking immediately if already cancelled."""
        with self._condition:
            already_cancelled = self.cancel_event.is_set()
            if not already_cancelled:
                self._cancel_callbacks.append(callback)
        if already_cancelled:
            callback()
            return lambda: None

        def unregister() -> None:
            with self._condition:
                try:
                    self._cancel_callbacks.remove(callback)
                except ValueError:
                    pass

        return unregister


_current_operation: ContextVar[ToolOperation | None] = ContextVar(
    "_current_operation", default=None
)


def current_tool_operation() -> ToolOperation | None:
    """Return the scheduler operation bound to the running tool handler."""
    return _current_operation.get()


class ToolCancelled(Exception):
    """Raised when an environment reaches a safe cancellation boundary."""


class ToolTimeout(ToolCancelled):
    """Raised when a tool call reaches its deadline before execution starts."""


class ToolLimitExceeded(Exception):
    """The task has exhausted its RPent tool-call budget."""


class ToolDrainTimeout(TimeoutError):
    """Timed out waiting for cancelled or idle tool operations to settle."""


def _validate_timeout(value: float, *, name: str) -> float:
    if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return float(value)


class ToolScheduler:
    """Serialize mutating calls, overlap readonly calls, and bound drain waits.

    One condition synchronizes admission, pause/close, budget accounting, and
    cancellation. Cancellation notifies queued and active operations; drain
    waits always have a finite deadline and raise :class:`ToolDrainTimeout`
    instead of blocking forever on a non-cooperative handler.
    """

    def __init__(self, *, drain_timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S) -> None:
        self.drain_timeout_s = _validate_timeout(drain_timeout_s, name="drain_timeout_s")
        self.condition = threading.Condition()
        self.pending: list[ToolOperation] = []
        self.active: set[ToolOperation] = set()
        self.paused = False
        self.closed = False
        self.limit: int | None = None
        self.calls = 0

    def acquire(
        self,
        *,
        readonly: bool,
        count_tool_call: bool = True,
        deadline: float | None = None,
    ) -> ToolOperation:
        """Admit one call when the scheduler is open and within budget.

        Raises:
            ToolCancelled: The scheduler is closed or paused.
            ToolTimeout: The call deadline passed before admission.
            ToolLimitExceeded: The task budget is exhausted.
        """
        with self.condition:
            if self.closed:
                raise ToolCancelled("Toolkit is closed.")
            if self.paused:
                raise ToolCancelled("Tool calls are paused.")
            call = ToolOperation(
                readonly=readonly,
                _condition=self.condition,
                deadline=deadline,
            )
            self.pending.append(call)
            self.condition.notify_all()
            try:
                while True:
                    if call.cancel_event.is_set():
                        raise ToolCancelled("tool operation interrupted")
                    if deadline is not None and time.monotonic() >= deadline:
                        raise ToolTimeout("tool operation deadline exceeded")
                    if (
                        count_tool_call
                        and self.limit is not None
                        and self.calls >= self.limit
                    ):
                        raise ToolLimitExceeded(
                            "RPent tool-call budget exhausted."
                        )
                    exclusive = next(
                        (item for item in self.pending if not item.readonly), None
                    )
                    if (
                        readonly
                        and exclusive is None
                        and all(item.readonly for item in self.active)
                    ) or (not readonly and not self.active and call is exclusive):
                        self.pending.remove(call)
                        self.active.add(call)
                        if count_tool_call:
                            self.calls += 1
                        return call
                    self.condition.wait()
            except BaseException:
                self.pending.remove(call)
                call.done = True
                self.condition.notify_all()
                raise

    def release(self, call: ToolOperation) -> None:
        with self.condition:
            self.active.remove(call)
            call.done = True
            self.condition.notify_all()

    def cancel(self, *, close: bool = False) -> list[ToolOperation]:
        """Pause admission, cancel queued and active calls, and return them.

        Each cancellation callback runs outside the lock and is isolated so one
        failing hook cannot skip the remaining hooks.
        """
        callbacks: list[Callable[[], None]] = []
        with self.condition:
            self.paused = True
            self.closed |= close
            calls = [*self.pending, *self.active]
            for call in calls:
                call.cancel_event.set()
                callbacks.extend(call._cancel_callbacks)
                call._cancel_callbacks.clear()
            self.condition.notify_all()
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logger.exception("Cancellation callback failed")
        return calls

    def drain(
        self, calls: list[ToolOperation], *, timeout_s: float | None = None
    ) -> None:
        """Wait until ``calls`` finish, raising :class:`ToolDrainTimeout`."""
        timeout = _validate_timeout(
            self.drain_timeout_s if timeout_s is None else timeout_s,
            name="timeout_s",
        )
        with self.condition:
            drained = self.condition.wait_for(
                lambda: all(call.done for call in calls), timeout=timeout
            )
            outstanding = sum(not call.done for call in calls)
        if not drained:
            raise ToolDrainTimeout(
                f"Timed out after {timeout:g}s waiting for {outstanding} "
                "tool operation(s) to drain"
            )

    def wait_for_idle(self, *, timeout_s: float | None = None) -> None:
        """Wait until no operation is active or queued."""
        timeout = _validate_timeout(
            self.drain_timeout_s if timeout_s is None else timeout_s,
            name="timeout_s",
        )
        with self.condition:
            idle = self.condition.wait_for(
                lambda: not self.active and not self.pending, timeout=timeout
            )
        if not idle:
            raise ToolDrainTimeout(
                f"Timed out after {timeout:g}s waiting for toolkit operations "
                "to drain"
            )

    def resume(self) -> None:
        """Reopen admission once no operation is active or queued."""
        with self.condition:
            if self.active or self.pending:
                raise RuntimeError("Wait for tool cleanup before resuming.")
            if not self.closed:
                self.paused = False


def validation_error(name: str, exc: ValidationError) -> ToolResult:
    """Convert a pydantic validation failure into a canonical tool error."""
    return ToolResult(
        data=error_payload(
            "invalid_arguments",
            f"bad arguments for {name}",
            errors=exc.errors(
                include_url=False,
                include_context=False,
                include_input=False,
            ),
        )
    )


def arguments_from_model(parameters: Any) -> dict[str, Any]:
    """Extract validated tool kwargs, preserving extra allowed fields."""
    kwargs = {
        field: getattr(parameters, field) for field in type(parameters).model_fields
    }
    kwargs.update(parameters.model_extra or {})
    return kwargs


class ToolRuntime:
    """Registry, scheduler, and dispatch pipeline shared by toolkits.

    Args:
        host: Environment binding implementing ``state``, ``get_env_state`` and
            ``publish_step`` when observation capture is enabled.
        capture_observations: Whether advancing tool calls trigger
            ``host.get_env_state`` and publish the resulting step.
        action_model_available: Whether declarations that require an action
            model are registered.
        drain_timeout_s: Default deadline for bounded drain waits.
    """

    def __init__(
        self,
        *,
        host: Any = None,
        capture_observations: bool = False,
        action_model_available: bool = True,
        drain_timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S,
    ) -> None:
        self.host = host
        self.capture_observations = capture_observations
        self.action_model_available = action_model_available
        self.scheduler = ToolScheduler(drain_timeout_s=drain_timeout_s)
        self._tools: dict[str, Tool] = {}

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def add_tool(self, tool: Tool, *, replace: bool = False) -> None:
        """Register a bound declaration, explicitly opting into replacement."""
        if tool._unbound_method:
            raise TypeError("Register an instance's tool method, not an unbound method")
        if tool.requires_action_model and not self.action_model_available:
            logger.info("Skipping tool %s: action model is unavailable", tool.name)
            return
        if tool.name in self._tools and not replace:
            raise ValueError(f"Tool already registered: {tool.name}")
        self._tools[tool.name] = tool

    def add_tools(self, tools: Iterable[Tool]) -> None:
        """Register declarations collected from explicitly chosen tool owners."""
        for tool in tools:
            self.add_tool(tool)

    def get_tool(self, name: str) -> Tool:
        """Return one registered declaration."""
        return self._tools[name]

    def has_tool(self, name: str) -> bool:
        """Whether ``name`` is registered."""
        return name in self._tools

    def tool_names(self) -> tuple[str, ...]:
        """Return registered tool names in declaration order."""
        return tuple(self._tools)

    def retain_tools(self, names: Iterable[str]) -> None:
        """Remove every registered tool whose name is not in ``names``."""
        allowed = frozenset(names)
        for name in list(self._tools):
            if name not in allowed:
                del self._tools[name]

    def list_tools(self) -> tuple[Tool, ...]:
        """Return declarations with run-specific template descriptions."""
        return tuple(
            replace(tool, description=substitute(tool.description))
            for tool in self._tools.values()
        )

    # ------------------------------------------------------------------
    # Budget and lifecycle
    # ------------------------------------------------------------------

    def set_tool_budget(self, limit: int | None) -> None:
        """Start a task's budget, or clear its limit with None after cleanup."""
        if limit is not None and limit < 1:
            raise ValueError("max_turns must be positive")
        with self.scheduler.condition:
            if self.scheduler.active or self.scheduler.pending:
                raise RuntimeError("Wait for tool cleanup before starting a task.")
            self.scheduler.limit = limit
            if limit is not None:
                self.scheduler.calls = 0
                self.scheduler.resume()

    @property
    def tool_calls_used(self) -> int:
        """Return admitted calls, including calls whose execution failed."""
        with self.scheduler.condition:
            return self.scheduler.calls

    @property
    def tool_limit_reached(self) -> bool:
        """Whether the configured task call budget has been exhausted."""
        with self.scheduler.condition:
            return (
                self.scheduler.limit is not None
                and self.scheduler.calls >= self.scheduler.limit
            )

    def wait_for_calls(self, *, timeout_s: float | None = None) -> None:
        """Wait until admitted and queued calls finish or raise on timeout."""
        self.scheduler.wait_for_idle(timeout_s=timeout_s)

    @contextmanager
    def tool_operation(self, *, readonly: bool) -> Iterator[None]:
        """Schedule an adapter-owned tool under the same budget and cancellation."""
        operation = self.scheduler.acquire(readonly=readonly)
        token = _current_operation.set(operation)
        try:
            yield
        finally:
            _current_operation.reset(token)
            self.scheduler.release(operation)

    def cancel_active_and_wait(self) -> None:
        """Pause admission, cancel queued and active calls, and drain boundedly."""
        self.scheduler.drain(self.scheduler.cancel())

    def resume_calls(self) -> None:
        """Reopen admission after interrupted calls have drained."""
        self.scheduler.resume()

    def raise_if_cancelled(self) -> None:
        """Raise at a safe cancellation boundary when an active call was cancelled."""
        with self.scheduler.condition:
            if any(call.cancel_event.is_set() for call in self.scheduler.active):
                raise ToolCancelled("tool operation interrupted")

    def _check_cancelled(self) -> None:
        """Invoke the host's cancellation policy at dispatch boundaries."""
        if self.host is not None:
            self.host.raise_if_cancelled()
        else:
            self.raise_if_cancelled()

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def execute_tool(
        self,
        name: str,
        input_dict: dict[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> ToolResult:
        """Validate and execute one tool call.

        Args:
            name: Registered tool name.
            input_dict: Raw model-supplied arguments.
            timeout_s: Optional admission deadline in seconds; calls that wait
                longer raise :class:`ToolTimeout`. Non-positive or non-finite
                values raise ValueError.
        """
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(
                data=error_payload("unknown_tool", f"unknown tool: {name}")
            )
        try:
            parameters = tool.args_schema.model_validate(input_dict, strict=True)
        except ValidationError as exc:
            return validation_error(name, exc)
        kwargs = arguments_from_model(parameters)
        deadline = None
        if timeout_s is not None:
            deadline = time.monotonic() + _validate_timeout(
                timeout_s, name="timeout_s"
            )
        try:
            operation = self.scheduler.acquire(
                readonly=tool.readonly,
                deadline=deadline,
            )
        except ToolTimeout as exc:
            return ToolResult(data=error_payload("tool_timeout", str(exc)))
        except ToolLimitExceeded as exc:
            return ToolResult(data=error_payload("tool_limit", str(exc)))
        except ToolCancelled as exc:
            return ToolResult(
                data=error_payload("tool_cancelled", str(exc), interrupted=True)
            )
        try:
            return self._run_operation(tool, name, input_dict, kwargs, operation)
        finally:
            self.scheduler.release(operation)

    def _run_operation(
        self,
        tool: Tool,
        name: str,
        input_dict: dict[str, Any],
        kwargs: dict[str, Any],
        operation: ToolOperation,
    ) -> ToolResult:
        from rpent.tools.common import _WriteAccessDenied

        started = time.perf_counter()
        capture = current_tool_call.get()
        token = _current_operation.set(operation)
        handler_started = False
        uncertain_on_error = (
            not tool.readonly
            if tool.uncertain_on_error is None
            else tool.uncertain_on_error
        )
        try:
            self._check_cancelled()
            if capture is not None:
                capture.start(action_source=tool.action_source)
            handler_started = True
            native = tool(**kwargs)
        except _WriteAccessDenied as exc:
            native = ToolResult(data=error_payload("permission_denied", str(exc)))
        except TypeError as exc:
            native = ToolResult(
                data=error_payload(
                    "invalid_arguments",
                    f"bad arguments for {name}: {exc}",
                    got=input_dict,
                ),
                execution_uncertain=handler_started and uncertain_on_error,
            )
        except ToolCancelled as exc:
            native = ToolResult(
                data=error_payload(
                    "tool_cancelled", str(exc), interrupted=True
                ),
                execution_uncertain=handler_started and uncertain_on_error,
            )
        except Exception as exc:
            logger.exception("Tool %s failed", name)
            native = ToolResult(
                data=error_payload(
                    "tool_error",
                    str(exc),
                    traceback=traceback.format_exc(),
                ),
                execution_uncertain=handler_started and uncertain_on_error,
            )
        finally:
            _current_operation.reset(token)

        if capture is not None and capture.started:
            capture.result(
                Payload(
                    format="rpent.tool_result",
                    format_version="1",
                    data={"data": native.data, "images": native.images},
                    completeness="complete",
                )
            )

        if (
            not tool.readonly
            and handler_started
            and self.capture_observations
        ):
            elapsed_s = round(time.perf_counter() - started, 2)
            result_dict = native.to_dict()
            command = {"action": name, **input_dict}
            record: StepRecord | None = None
            try:
                assert self.host is not None
                observed = self.host.get_env_state(
                    command=command,
                    result=result_dict,
                    elapsed_s=elapsed_s,
                )
            except Exception as exc:
                logger.exception("State capture failed after %s", name)
                native.data["state_capture_error"] = str(exc)
                if not native.is_error:
                    native.data.update(
                        error_payload(
                            "state_capture_failed",
                            f"failed to capture state after {name}: {exc}",
                        )
                    )
                native.data.setdefault("traceback", traceback.format_exc())
                native.execution_uncertain = True
            else:
                assert self.host is not None
                record = self.host.state.latest_record()
                merged = dict(observed.data)
                if native.is_error:
                    for key, value in native.data.items():
                        merged.setdefault(key, value)
                    merged["error"] = native.data["error"]
                    merged["success"] = False
                elif tool.preserve_result and native.data:
                    merged.setdefault("tool_result", native.data)
                native = ToolResult(
                    data=merged,
                    images=native.images + observed.images,
                    execution_uncertain=(
                        native.execution_uncertain or observed.execution_uncertain
                    ),
                )
            if record is not None:
                assert self.host is not None
                self.host.publish_step(record)

        try:
            json.dumps(native.to_dict(), allow_nan=False, default=str)
        except (TypeError, ValueError) as exc:
            native = ToolResult(
                data=error_payload(
                    "tool_result_serialization_failed",
                    f"Tool result serialization failed: {exc}",
                ),
                images=native.images,
                execution_uncertain=native.execution_uncertain,
            )
        if capture is not None:
            capture.finish(
                "cancelled"
                if native.data.get("code") == "tool_cancelled"
                else "failed"
                if native.is_error
                else "completed",
                str(native.data.get("error", "")),
            )
        return native

    def refresh_observation(self) -> ToolResult:
        """Capture and publish a fresh observation without spending budget."""
        if self.host is None:
            raise RuntimeError("Tool runtime has no environment host")
        operation = self.scheduler.acquire(
            readonly=False, count_tool_call=False
        )
        try:
            self._check_cancelled()
            previous = self.host.state.latest_record()
            observed = self.host.get_env_state(
                command={"action": "refresh_observation"},
                result={},
                elapsed_s=0,
            )
            record = self.host.state.latest_record()
            if record is not None and (
                previous is None or record.step_idx != previous.step_idx
            ):
                self.host.publish_step(record)
            self._check_cancelled()
            return observed
        finally:
            self.scheduler.release(operation)


class Toolkit:
    """Agent-facing tool container bound to a session state.

    Subclasses register robot tools during ``__init__`` via
    :meth:`add_tool` and override :meth:`register_common_tools` when they need
    additional base declarations. Planner-facing discovery and dispatch are
    delegated to a :class:`ToolRuntime`.
    """

    capture_observations = True

    def __init__(
        self,
        *,
        dashboard_events: DashboardEventSink,
        state: Any = None,
        memory: "MemoryManager | None",
        action_model_available: bool = True,
        drain_timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S,
    ) -> None:
        self._registered_mcp_servers: set[str] = set()
        self._dashboard_events = dashboard_events
        self._state = state
        self._memory = memory
        self._runtime = ToolRuntime(
            host=self,
            capture_observations=self.capture_observations,
            action_model_available=action_model_available,
            drain_timeout_s=drain_timeout_s,
        )
        self.register_common_tools()

    # ------------------------------------------------------------------
    # Runtime delegation
    # ------------------------------------------------------------------

    @property
    def scheduler(self) -> ToolScheduler:
        """Return the runtime scheduler for environment lifecycle hooks."""
        return self._runtime.scheduler

    @property
    def memory(self) -> "MemoryManager | None":
        """Return the toolkit's memory manager, or None when memory is disabled."""
        return self._memory

    @property
    def state(self) -> EnvState:
        """Return the run's artifact and step store."""
        if self._state is None:
            raise RuntimeError("toolkit has no environment state")
        return self._state

    def add_tool(self, tool: Tool, *, replace: bool = False) -> None:
        """Register a bound declaration, explicitly opting into replacement.

        Args:
            tool: A decorated function or bound instance method.
            replace: Replace an existing declaration, for robot-specific tools
                or execution guards such as an exploration finish check.
        """
        self._runtime.add_tool(tool, replace=replace)

    def add_tools(self, tools: Iterable[Tool]) -> None:
        """Register declarations collected from explicitly chosen tool owners."""
        self._runtime.add_tools(tools)

    def get_tool(self, name: str) -> Tool:
        """Return one registered declaration by name."""
        return self._runtime.get_tool(name)

    def has_tool(self, name: str) -> bool:
        """Whether a tool with ``name`` is registered."""
        return self._runtime.has_tool(name)

    def tool_names(self) -> tuple[str, ...]:
        """Return registered tool names in declaration order."""
        return self._runtime.tool_names()

    def retain_tools(self, names: Iterable[str]) -> None:
        """Remove every registered tool whose name is not in ``names``."""
        self._runtime.retain_tools(names)

    def list_tools(self) -> tuple[Tool, ...]:
        """Return declarations with run-specific descriptions resolved."""
        return self._runtime.list_tools()

    def set_tool_budget(self, limit: int | None) -> None:
        """Start a task's budget, or clear its limit with None after cleanup."""
        self._runtime.set_tool_budget(limit)

    @property
    def tool_calls_used(self) -> int:
        """Return admitted calls, including calls whose execution failed."""
        return self._runtime.tool_calls_used

    @property
    def tool_limit_reached(self) -> bool:
        """Whether the configured task call budget has been exhausted."""
        return self._runtime.tool_limit_reached

    def wait_for_calls(self, *, timeout_s: float | None = None) -> None:
        """Wait until admitted and queued calls finish or raise on timeout."""
        self._runtime.wait_for_calls(timeout_s=timeout_s)

    @contextmanager
    def tool_operation(self, *, readonly: bool) -> Iterator[None]:
        """Schedule an adapter-owned tool under the same budget and cancellation."""
        with self._runtime.tool_operation(readonly=readonly):
            yield

    def execute_tool(
        self,
        name: str,
        input_dict: dict[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> ToolResult:
        """Validate one call, execute it, and capture state for advancing tools."""
        return self._runtime.execute_tool(name, input_dict, timeout_s=timeout_s)

    def refresh_observation(self) -> ToolResult:
        """Capture and publish a fresh observation without executing an action.

        Capture runs exclusively. A paused or closed toolkit raises ToolCancelled.
        If the refresh is cancelled during capture, a completed step is published
        before ToolCancelled reaches the caller. Only the caller owning
        cancellation may resume calls.

        Returns:
            The fresh native observation, including its images.
        """
        return self._runtime.refresh_observation()

    def publish_step(self, record: StepRecord) -> None:
        """Publish one recorded environment step to the dashboard sink."""
        self._dashboard_events.emit(
            StepRecordEvent(
                record=record,
                env_state=self._state,
            )
        )

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def register_common_tools(self) -> None:
        """Register base declarations; subclasses may extend or replace them."""
        from rpent.tools.common import CommonTools

        common = CommonTools(memory=self._memory)
        if self._memory is None:
            self.add_tool(common.finish)
            return

        self._memory.check_layout()
        for declaration in iter_tools(common):
            if declaration.name in {"read_text_file", "list_dir"}:
                declaration = replace(
                    declaration,
                    description=declaration.description
                    + self._memory.file_tool_description,
                )
            self.add_tool(declaration)

    def is_mcp_server_registered(self, name: str) -> bool:
        """Whether ``name`` was registered explicitly through MCP tool selection."""
        return name in self._registered_mcp_servers

    def mark_mcp_server_registered(self, name: str) -> None:
        """Record an MCP server as explicitly registered on this toolkit."""
        self._registered_mcp_servers.add(name)

    def add_mcp_servers(
        self,
        servers: Sequence["McpServerSpec"],
    ) -> tuple[str, ...]:
        """Register tools from external MCP servers onto this toolkit.

        Servers already registered explicitly via :meth:`add_mcp_tools` are
        skipped so a robot can customize specific servers without duplicating
        them when ``get_toolkit`` attaches remaining ``RunConfig.mcp_servers``.

        Args:
            servers: Validated MCP server specs, usually ``RunConfig.mcp_servers``.

        Returns:
            The registered ``<server>__<tool>`` tool names.
        """
        from rpent.tools.mcp_tools import register_mcp_servers

        return register_mcp_servers(self, servers)

    def add_mcp_tools(
        self,
        servers: Sequence["McpServerSpec"],
        *,
        tools: Mapping[str, Sequence[str]],
        sync_with_robot: bool | None = None,
    ) -> tuple[str, ...]:
        """Register selected external MCP tools explicitly in robot code.

        Each registered tool is named ``<server>__<tool>`` and exposed through
        every online planner. Servers listed in ``tools`` are marked registered
        so automatic server attachment skips them.

        Args:
            servers: Candidate specs, usually ``RunConfig.mcp_servers``.
            tools: Server name to the remote tool names to register. Servers
                not listed are ignored.
            sync_with_robot: Override ``spec.sync_with_robot`` for these tools.
                When ``True``, calls run exclusively alongside robot actions,
                trigger ``get_env_state``, and preserve their payload under
                ``tool_result``.

        Returns:
            The registered ``<server>__<tool>`` tool names.
        """
        from rpent.tools.mcp_tools import register_mcp_tools

        return register_mcp_tools(
            self, servers, tools=tools, sync_with_robot=sync_with_robot
        )

    # ------------------------------------------------------------------
    # Lifecycle hooks
    # ------------------------------------------------------------------

    def cancel_active_and_wait(self) -> None:
        """Pause admission, cancel queued and active calls, and drain boundedly."""
        self._runtime.cancel_active_and_wait()

    def resume_calls(self) -> None:
        """Reopen admission after interrupted calls have drained."""
        self._runtime.resume_calls()

    def raise_if_cancelled(self) -> None:
        """Raise at an environment-defined safe cancellation boundary."""
        self._runtime.raise_if_cancelled()

    def close(self) -> None:
        """Close admission and drain calls before subclasses release resources."""
        self.scheduler.cancel(close=True)
        self.cancel_active_and_wait()

    def get_env_state(
        self,
        *,
        command: dict[str, Any],
        result: dict[str, Any],
        elapsed_s: float,
    ) -> ToolResult:
        """Capture and return the observation produced by a stateful tool."""
        raise NotImplementedError

    def exploration_continuation(self, *, explicit: bool = False) -> str | None:
        """Return a rule-checked continuation at an idle planner boundary."""
        return None

    def solved(self) -> bool:
        """Whether the env has reported the task complete.

        Ground truth for the session loop: an agent may call ``finish`` with
        ``status="success"`` on a cell it did not actually finish, so the
        handoff decision reads the environment, not the agent.
        """
        raise NotImplementedError

    def evaluation_metrics(self, *, success: bool | None) -> dict[str, Any]:
        """Collect run metrics after tools drain and before runtime shutdown.

        Args:
            success: The environment verdict collected for this episode.

        Returns:
            Robot-specific metrics for result artifacts, not planner feedback.
        """
        return {}

    def write_recipe(self, recipe_tag: str) -> str | None:
        """Write a replay recipe for this robot, if supported."""
        return None
