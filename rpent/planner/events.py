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

"""Event sink protocol decoupling ``ContextPlanner`` from Dashboard concrete types."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from rpent.dashboard.events import DashboardEventSink
    from rpent.planner.backends.base import BackendResult


@runtime_checkable
class PlannerEventSink(Protocol):
    """Outer observer receiving structured events from ``ContextPlanner``."""

    @property
    def enabled(self) -> bool:
        """Whether event emission is active."""
        ...

    def on_response(self, turn: int, result: BackendResult) -> None:
        """Called after each backend ``submit()`` returns."""
        ...

    def on_tool_result(self, turn: int, outcome: Any) -> None:
        """Called after each driver ``execute_step()`` finishes."""
        ...

    def on_stop(self, reason: str) -> None:
        """Called when the planner loop terminates."""
        ...

    def emit_status(
        self,
        message: str,
        *,
        level: str = "info",
        phase: str = "planner",
    ) -> None:
        """Emit an informational status event."""
        ...

    def emit_transcript(self, payload: Mapping[str, Any]) -> None:
        """Emit a structured transcript payload."""
        ...


class NullPlannerEventSink:
    """No-op :class:`PlannerEventSink` implementation."""

    @property
    def enabled(self) -> bool:
        return False

    def on_response(self, turn: int, result: BackendResult) -> None:
        del turn, result

    def on_tool_result(self, turn: int, outcome: Any) -> None:
        del turn, outcome

    def on_stop(self, reason: str) -> None:
        del reason

    def emit_status(
        self,
        message: str,
        *,
        level: str = "info",
        phase: str = "planner",
    ) -> None:
        del message, level, phase

    def emit_transcript(self, payload: Mapping[str, Any]) -> None:
        del payload


class DashboardPlannerEventSink:
    """Adapt a :class:`~rpent.dashboard.events.DashboardEventSink` to ``PlannerEventSink``."""

    def __init__(self, sink: DashboardEventSink | None = None) -> None:
        if sink is None:
            from rpent.dashboard.events import NullDashboardEventSink

            sink = NullDashboardEventSink()
        self._sink: DashboardEventSink = sink

    @property
    def dashboard_sink(self) -> DashboardEventSink:
        """Return the underlying Dashboard sink."""
        return self._sink

    @property
    def enabled(self) -> bool:
        return bool(self._sink.enabled)

    def on_response(self, turn: int, result: BackendResult) -> None:
        del turn, result

    def on_tool_result(self, turn: int, outcome: Any) -> None:
        del turn, outcome

    def on_stop(self, reason: str) -> None:
        del reason

    def emit_status(
        self,
        message: str,
        *,
        level: str = "info",
        phase: str = "planner",
    ) -> None:
        if not self._sink.enabled:
            return
        from rpent.dashboard.events import StatusEvent

        self._sink.emit(StatusEvent(message, level=level, phase=phase))

    def emit_transcript(self, payload: Mapping[str, Any]) -> None:
        if not self._sink.enabled:
            return
        from rpent.dashboard.events import TranscriptEvent

        self._sink.emit(TranscriptEvent(dict(payload)))
