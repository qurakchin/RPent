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

"""Backend-neutral protocols for RPent-managed planner turns."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from rpent.planner.context.strategy import Request
    from rpent.planner.context.types import ThinkingPart, ToolCallPart


@dataclass(frozen=True)
class BackendResult:
    """Normalized outcome of a single ``PlannerBackend.submit()`` call."""

    text: str = ""
    tool_calls: tuple[ToolCallPart | dict[str, Any], ...] = ()
    finish_reason: str | None = None
    usage: Mapping[str, int] = field(default_factory=dict)
    reasoning_text: str = ""
    thinking_parts: tuple[ThinkingPart, ...] = ()
    no_code_reason: str | None = None
    accepted_code: str | None = None
    error: str | None = None
    is_timeout: bool = False
    is_cancelled: bool = False
    is_transient: bool = False
    is_context_overflow: bool = False
    extra_metadata: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class PydanticAICaptureProtocol(Protocol):
    """Capture hook for the Pydantic AI backend (``CapturingModel`` wrapper)."""

    def wrap_model(self, model: Any) -> Any:
        """Wrap an underlying model client (e.g. with ``CapturingModel``)."""
        ...

    def before_request(self, ctx: Any) -> None:
        """Notify capture before a model request is sent."""
        ...

    def get_tool_call(self, ctx: Any, call_id: str) -> Any:
        """Return the active capture handle for ``call_id``, if any."""
        ...

    def feedback(self, ctx: Any, kind: str, payload: Mapping[str, Any]) -> None:
        """Record structured submission feedback on the capture stream."""
        ...

    def pop_tool_call(self, ctx: Any, call_id: str) -> None:
        """Discard a captured tool call handle after rejection or completion."""
        ...

    def settle(self, run_id: str, reason: str) -> None:
        """Finalize capture state for ``run_id`` at turn end."""
        ...


@runtime_checkable
class DeferredTraceCaptureProtocol(Protocol):
    """Capture hook for deferred CLI/MCP rollout traces (Codex backend)."""

    def get_current_tool_call(self) -> Any:
        """Return the ambient contextvar tool-call capture handle (Codex MCP)."""
        ...

    def trace_dir(self) -> Path | None:
        """Return the active trace root directory for CLI/SDK backends."""
        ...

    def finalize(self, *, skip_reason: str | None = None) -> Mapping[str, Any]:
        """Finalize deferred rollout capture and return summary metadata."""
        ...

    def extra_metadata(self) -> Mapping[str, Any]:
        """Return finalized capture metadata to merge into ``PlannerResult``."""
        ...


CaptureHook = PydanticAICaptureProtocol | DeferredTraceCaptureProtocol


@runtime_checkable
class PlannerBackend(Protocol):
    """Single-step model backend invoked by ``ContextPlanner``."""

    transport_name: str
    requires_auto_tool_choice: bool

    async def submit(
        self,
        request: Request,
        *,
        tools: Sequence[Any] = (),
        tool_choice: str | None = None,
        tool_gate: Any | None = None,
        capture: CaptureHook | None = None,
        **kwargs: Any,
    ) -> BackendResult:
        """Submit ``request`` and return a normalized :class:`BackendResult`."""
        ...
