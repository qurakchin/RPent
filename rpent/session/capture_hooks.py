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

"""Session-layer ``CaptureHook`` implementations for planner backends."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rpent.session import EnvState


class PydanticAICaptureHook:
    """``CaptureHook`` wrapping a Pydantic AI model in ``CapturingModel``.

    Produces the same ``pydantic_ai.model_request`` /
    ``pydantic_ai.model_response`` payloads consumed by
    ``components/tools/flywheel/vlm_api.py``.
    """

    def __init__(self, env_state: EnvState | None, conversation_id: str) -> None:
        self._env_state = env_state
        self._conversation_id = conversation_id
        self._capture: Any = None

    def wrap_model(self, model: Any) -> Any:
        """Wrap ``model`` in ``CapturingModel`` when an active task exists."""
        if self._env_state is None or self._env_state.get_task() is None:
            self._capture = None
            return model
        if (
            self._capture is None
            or getattr(self._capture, "wrapped", None) is not model
        ):
            from rpent.session.planner_capture import CapturingModel

            self._capture = CapturingModel(
                model, self._env_state, self._conversation_id
            )
        return self._capture

    def before_request(self, ctx: Any) -> None:
        """Delegate request-start bookkeeping to ``CapturingModel``."""
        if self._capture is not None:
            self._capture.before_request(ctx)

    def get_tool_call(self, ctx: Any, call_id: str) -> Any:
        """Return the active ``ToolCallCapture`` handle for ``call_id``, if any."""
        if self._capture is None:
            return None
        return self._capture.calls.get((ctx.run_id, ctx.run_step, call_id))

    def feedback(self, ctx: Any, kind: str, payload: Mapping[str, Any]) -> None:
        """Record structured submission feedback via ``CapturingModel``."""
        if self._capture is not None:
            self._capture.feedback(ctx, kind, dict(payload))

    def pop_tool_call(self, ctx: Any, call_id: str) -> None:
        """Discard a captured tool-call handle after acceptance or completion."""
        if self._capture is not None:
            self._capture.calls.pop((ctx.run_id, ctx.run_step, call_id), None)

    def settle(self, run_id: str, reason: str) -> None:
        """Finalize any remaining capture handles for ``run_id``."""
        if self._capture is not None:
            self._capture.settle(run_id, reason)

    def get_current_tool_call(self) -> Any:
        """Unused by the Pydantic AI backend."""
        return None

    def trace_dir(self) -> Path | None:
        """Unused by the Pydantic AI backend."""
        return None

    def finalize(self, *, skip_reason: str | None = None) -> Mapping[str, Any]:
        """Unused by the Pydantic AI backend."""
        del skip_reason
        return {}

    def extra_metadata(self) -> Mapping[str, Any]:
        """Unused by the Pydantic AI backend."""
        return {}


class CodexCaptureHook:
    """``CaptureHook`` coordinating ambient MCP capture and deferred Codex traces."""

    def __init__(self, env_state: EnvState | None) -> None:
        self._env_state = env_state
        self._trace_root: Path | None = (
            env_state.trajectory_dir / "codex" / uuid.uuid4().hex
            if env_state is not None and env_state.get_task() is not None
            else None
        )
        self._trace_stats: dict[str, Any] | None = None

    @property
    def env_state(self) -> EnvState | None:
        """Expose ``EnvState`` for ``HttpMcpServer`` via ``toolkit.optional_state``."""
        return self._env_state

    def _ensure_trace_root(self) -> Path | None:
        if (
            self._trace_root is None
            and self._env_state is not None
            and self._env_state.get_task() is not None
        ):
            self._trace_root = (
                self._env_state.trajectory_dir / "codex" / uuid.uuid4().hex
            )
        return self._trace_root

    def wrap_model(self, model: Any) -> Any:
        """No-op for the Codex backend."""
        return model

    def before_request(self, ctx: Any) -> None:
        """No-op for the Codex backend."""
        del ctx

    def get_tool_call(self, ctx: Any, call_id: str) -> Any:
        """No-op for the Codex backend."""
        del ctx, call_id
        return None

    def feedback(self, ctx: Any, kind: str, payload: Mapping[str, Any]) -> None:
        """No-op for the Codex backend."""
        del ctx, kind, payload

    def pop_tool_call(self, ctx: Any, call_id: str) -> None:
        """No-op for the Codex backend."""
        del ctx, call_id

    def settle(self, run_id: str, reason: str) -> None:
        """No-op for the Codex backend."""
        del run_id, reason

    def get_current_tool_call(self) -> Any:
        """Return the ambient ``current_tool_call`` handle for MCP bridge calls."""
        from rpent.session.env_capture import current_tool_call

        return current_tool_call.get()

    def trace_dir(self) -> Path | None:
        """Return the active Codex rollout trace root directory, if recording."""
        return self._ensure_trace_root()

    def finalize(self, *, skip_reason: str | None = None) -> Mapping[str, Any]:
        """Finalize deferred Codex rollout trace capture and cache summary stats."""
        trace_root = self._ensure_trace_root()
        if (
            self._env_state is None
            or self._env_state.get_task() is None
            or trace_root is None
        ):
            return {}
        from rpent.session.codex_capture import finalize_codex_capture

        stats = finalize_codex_capture(
            self._env_state, trace_root, skip_reason=skip_reason
        )
        self._trace_stats = dict(stats)
        return self._trace_stats

    def extra_metadata(self) -> Mapping[str, Any]:
        """Return ``{"codex_trace": ...}`` when trace capture has been finalized."""
        return (
            {"codex_trace": self._trace_stats} if self._trace_stats is not None else {}
        )


__all__ = ["CodexCaptureHook", "PydanticAICaptureHook"]
