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

"""Programmatic and online RL rollout planner over OpenAI Chat Completions.

Thin wrapper preserving the public ``RolloutPlanner`` API while delegating
loop execution to :class:`~rpent.planner.context_planner.ContextPlanner`,
:class:`~rpent.planner.rollout.driver._RolloutDriver`, and
:class:`~rpent.planner.backends.openai.OpenAIBackend`.
"""

from __future__ import annotations

import asyncio
import queue
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from rpent.planner.backends.openai import (
    OpenAIBackend,
    RolloutModelError,
    _context_overflow,
    _require_positive_int,
    _transport_error_types,
)
from rpent.planner.base import (
    Planner,
    PlannerCancellation,
    PlannerResult,
    run_planner_loop,
)
from rpent.planner.cancel import PlannerCancelController
from rpent.planner.context.prefix_compaction import (
    DEFAULT_PREFIX_COMPACTION,
    PrefixCompactionConfig,
)
from rpent.planner.context.strategy import BaseCompactionStrategy
from rpent.planner.context_planner import ContextPlanner
from rpent.planner.rollout.driver import (
    DEFAULT_TOOL_IMAGE_ENVELOPE,
    TAGGED_TOOL_IMAGE_ENVELOPE,
    _RolloutDriver,
    _tool_schemas,
)
from rpent.planner.rollout.validation import DEFAULT_MAX_PARALLEL_READ_CALLS, ToolGuard
from rpent.planner.stop import build_stop_info

if TYPE_CHECKING:
    from rpent.components.env.scene import SceneCache
    from rpent.dashboard.interaction import DashboardInteractionPort
    from rpent.tools.toolkit import Toolkit

__all__ = [
    "DEFAULT_TOOL_IMAGE_ENVELOPE",
    "RolloutModelError",
    "RolloutPlanner",
    "TAGGED_TOOL_IMAGE_ENVELOPE",
    "_context_overflow",
    "_tool_schemas",
    "_transport_error_types",
]


class RolloutPlanner(Planner):
    """Streaming programmatic/RL rollout planner with KV-cache-friendly compaction.

    Targets any OpenAI-compatible ``AsyncOpenAI`` client (vLLM, SGLang, OpenAI,
    or an RL trainer's ``SessionServer``) without depending on ``pydantic-ai``.
    Interactive CLI steering (``input_queue`` / ``dashboard_interaction``) is
    not used by this lightweight backend.
    """

    def __init__(
        self,
        *,
        client: Any,
        model: str,
        max_tokens: int = 8192,
        compaction: BaseCompactionStrategy
        | PrefixCompactionConfig
        | None = DEFAULT_PREFIX_COMPACTION,
        reasoning_effort: str | None = None,
        preserve_finish_reason: bool = False,
        max_output_retries: int = 1,
        max_parallel_read_calls: int = DEFAULT_MAX_PARALLEL_READ_CALLS,
        tool_guard_factory: Callable[[], ToolGuard] | None = None,
        tool_image_envelope: tuple[str, str] = DEFAULT_TOOL_IMAGE_ENVELOPE,
        count_text: Callable[[str], int] | None = None,
        count_image_tokens: Callable[[bytes], int] | None = None,
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string")
        if (
            isinstance(max_output_retries, bool)
            or not isinstance(max_output_retries, int)
            or max_output_retries < 0
        ):
            raise ValueError("max_output_retries must be a non-negative integer")
        self._client = client
        self._model = model
        self._max_tokens = _require_positive_int("max_tokens", max_tokens)
        self._compaction = compaction
        self._reasoning_effort = reasoning_effort
        self._preserve_finish_reason = bool(preserve_finish_reason)
        self._max_output_retries = max_output_retries
        self._max_parallel_read_calls = _require_positive_int(
            "max_parallel_read_calls", max_parallel_read_calls
        )
        self._tool_guard_factory = tool_guard_factory
        self._tool_image_envelope = tool_image_envelope
        self._count_text = count_text
        self._count_image_tokens = count_image_tokens

    def solve(
        self,
        *,
        system_prompt: str,
        user_message: str,
        toolkit: Toolkit,
        max_turns: int,
        input_queue: queue.Queue[str | None] | None = None,
        dashboard_interaction: DashboardInteractionPort | None = None,
        cancellation: PlannerCancellation | None = None,
        budget_exhausted: Callable[[], bool] | None = None,
        scene_cache: SceneCache | None = None,
        tool_guard: ToolGuard | None = None,
        cancel_controller: PlannerCancelController | None = None,
    ) -> PlannerResult:
        """Run the streaming rollout loop synchronously with optional cancellation."""
        del input_queue, dashboard_interaction
        controller = (
            cancel_controller
            if cancel_controller is not None
            else PlannerCancelController()
        )
        try:
            return run_planner_loop(
                self.asolve(
                    system_prompt=system_prompt,
                    user_message=user_message,
                    toolkit=toolkit,
                    max_turns=max_turns,
                    budget_exhausted=budget_exhausted,
                    scene_cache=scene_cache,
                    tool_guard=tool_guard,
                    cancel_controller=controller,
                ),
                cancellation,
                cancel_controller=controller,
            )
        except asyncio.CancelledError:
            if cancellation is not None and cancellation.requested:
                if scene_cache is not None:
                    scene_cache.discard()
                return PlannerResult(
                    stop_reason="cancelled",
                    stop_info=build_stop_info(
                        reason="cancelled",
                        detail="cancelled",
                        execution_certain=False,
                        process_interrupted=True,
                        discard_scene=True,
                    ),
                )
            raise

    async def asolve(
        self,
        *,
        system_prompt: str,
        user_message: str,
        toolkit: Toolkit,
        max_turns: int,
        budget_exhausted: Callable[[], bool] | None = None,
        scene_cache: SceneCache | None = None,
        tool_guard: ToolGuard | None = None,
        cancel_controller: PlannerCancelController | None = None,
    ) -> PlannerResult:
        """Run the streaming rollout tool-calling loop asynchronously."""
        backend = OpenAIBackend(
            client=self._client,
            model=self._model,
            max_tokens=self._max_tokens,
            reasoning_effort=self._reasoning_effort,
            preserve_finish_reason=self._preserve_finish_reason,
            error_types_fn=lambda: _transport_error_types(),
        )
        driver = _RolloutDriver(
            max_turns=max_turns,
            compaction=self._compaction,
            max_output_retries=self._max_output_retries,
            max_parallel_read_calls=self._max_parallel_read_calls,
            tool_guard_factory=self._tool_guard_factory,
            tool_guard=tool_guard,
            tool_image_envelope=self._tool_image_envelope,
            count_text=self._count_text,
            count_image_tokens=self._count_image_tokens,
            budget_exhausted=budget_exhausted,
            scene_cache=scene_cache,
        )
        planner = ContextPlanner(backend, driver)
        return await planner._arun(
            system_prompt=system_prompt,
            user_message=user_message,
            toolkit=toolkit,
            max_turns=max_turns,
            budget_exhausted=budget_exhausted,
            scene_cache=scene_cache,
            cancel_controller=cancel_controller,
        )
