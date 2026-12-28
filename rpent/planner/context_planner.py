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

"""Unified single-loop planner driven by a ``PlannerBackend`` and ``_ModeDriver``.

Mode-driver contract (shared by ``_RolloutDriver`` and future ``_CodeCellDriver``):

Required methods on :class:`_ModeDriver`:
    ``prepare_system_prompt(self, raw: str, backend: PlannerBackend) -> str``
        Transform the raw system prompt for ``backend`` (e.g. tool-choice hints).
    ``async def before_step(self, ctx: StepContext, backend: PlannerBackend) -> Request``
        Build the neutral :class:`Request` to submit for the current turn.
    ``async def execute_step(self, result: BackendResult, toolkit: Any) -> StepOutcome``
        Interpret ``result``, run any tools/cells, update history, and return
        a :class:`StepOutcome` indicating whether to continue, retry the step
        (``retry_step=True``, e.g. after overflow compaction), or stop.

Optional hooks resolved via ``getattr`` (none required for minimal drivers):
    ``async def on_start(self, ctx: StepContext, backend: PlannerBackend) -> StepOutcome | None``
        Pre-loop setup (e.g. ``initial_observation()``). Return a terminal
        ``StepOutcome`` to exit before turn 1.
    ``def should_stop(self, ctx: StepContext) -> StepOutcome | None``
        Pre-request guard (e.g. ``tool_limit_reached``, ``budget_exhausted``).
    ``def submit_options(self, ctx: StepContext, backend: PlannerBackend) -> Mapping[str, Any]``
        Return optional keys ``tools``, ``tool_choice``, ``tool_gate``,
        ``capture``, and ``kwargs`` forwarded to ``backend.submit()``.
    ``def finalize_result(self, *, outcome: StepOutcome | None, stop_reason: str, error: str | None) -> PlannerResult``
        Assemble the final :class:`PlannerResult` (transcript, stats, stop info).
    ``def on_abort(self) -> None``
        Cleanup hook invoked on internal or external cancellation (e.g. ``scene_cache.discard()``).
"""

from __future__ import annotations

import asyncio
import queue
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from rpent.planner.backends.base import BackendResult, PlannerBackend
from rpent.planner.base import (
    Planner,
    PlannerCancellation,
    PlannerResult,
    run_planner_loop,
)
from rpent.planner.cancel import InternalCancelError, PlannerCancelController
from rpent.planner.events import NullPlannerEventSink, PlannerEventSink
from rpent.planner.stop import build_stop_info

if TYPE_CHECKING:
    from rpent.dashboard.interaction import DashboardInteractionPort
    from rpent.planner.context.strategy import Request
    from rpent.tools.toolkit import Toolkit


@dataclass(frozen=True)
class StepContext:
    """Per-turn context passed from :class:`ContextPlanner` to a mode driver."""

    system_prompt: str
    user_message: str
    toolkit: Any
    max_turns: int
    turn: int
    budget_exhausted: Callable[[], bool] | None = None
    scene_cache: Any | None = None
    event_sink: PlannerEventSink | None = None
    cancel_controller: PlannerCancelController | None = None
    input_queue: queue.Queue[str | None] | None = None
    dashboard_interaction: Any | None = None


@dataclass(frozen=True)
class StepOutcome:
    """Outcome returned by ``_ModeDriver.execute_step()`` for one backend call."""

    stop_reason: str | None = None
    finish_result: dict[str, Any] | None = None
    stop_info: dict[str, Any] | None = None
    error: str | None = None
    retry_step: bool = False
    tool_results: tuple[Any, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class _ModeDriver(Protocol):
    """Mode-specific driver plugged into :class:`ContextPlanner`."""

    def prepare_system_prompt(self, raw: str, backend: PlannerBackend) -> str:
        """Adapt the raw system prompt for ``backend``."""
        ...

    async def before_step(self, ctx: StepContext, backend: PlannerBackend) -> Request:
        """Prepare the next model request for ``backend.submit()``."""
        ...

    async def execute_step(self, result: BackendResult, toolkit: Any) -> StepOutcome:
        """Process ``result`` and execute any requested tools or code cells."""
        ...


class ContextPlanner(Planner):
    """Generic multi-turn planner orchestrating a backend, driver, sink, and cancel controller."""

    def __init__(
        self,
        backend: PlannerBackend,
        driver: Any,
        *,
        event_sink: PlannerEventSink | None = None,
        cancel_controller: PlannerCancelController | None = None,
    ) -> None:
        self.backend = backend
        self.driver = driver
        self.event_sink: PlannerEventSink = (
            event_sink if event_sink is not None else NullPlannerEventSink()
        )
        self._cancel_controller = cancel_controller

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
        scene_cache: Any | None = None,
    ) -> PlannerResult:
        """Run the planner loop synchronously with optional cancellation."""
        controller = (
            self._cancel_controller
            if self._cancel_controller is not None
            else PlannerCancelController()
        )
        return run_planner_loop(
            self._arun(
                system_prompt=system_prompt,
                user_message=user_message,
                toolkit=toolkit,
                max_turns=max_turns,
                budget_exhausted=budget_exhausted,
                scene_cache=scene_cache,
                input_queue=input_queue,
                dashboard_interaction=dashboard_interaction,
                cancel_controller=controller,
            ),
            cancellation,
            cancel_controller=controller,
        )

    def _finalize(
        self,
        *,
        outcome: StepOutcome | None,
        stop_reason: str,
        error: str | None = None,
        stop_info: dict[str, Any] | None = None,
    ) -> PlannerResult:
        finalize_fn = getattr(self.driver, "finalize_result", None)
        if callable(finalize_fn):
            return finalize_fn(
                outcome=outcome,
                stop_reason=stop_reason,
                error=error,
            )
        return PlannerResult(
            finish_result=None if outcome is None else outcome.finish_result,
            stop_reason=stop_reason,
            stop_info=stop_info
            or (outcome.stop_info if outcome and outcome.stop_info else None)
            or build_stop_info(reason=stop_reason, detail=error),
            error=error,
        )

    def _notify_abort(self) -> None:
        abort_fn = getattr(self.driver, "on_abort", None)
        if callable(abort_fn):
            abort_fn()

    def _cancelled_result(self, reason: str) -> PlannerResult:
        stop_info = build_stop_info(
            reason="cancelled",
            detail=reason,
            execution_certain=False,
            process_interrupted=True,
            discard_scene=True,
        )
        outcome = StepOutcome(
            stop_reason="cancelled",
            stop_info=stop_info,
            error=reason,
        )
        return self._finalize(
            outcome=outcome,
            stop_reason="cancelled",
            error=reason,
            stop_info=stop_info,
        )

    async def _arun(
        self,
        *,
        system_prompt: str,
        user_message: str,
        toolkit: Any,
        max_turns: int,
        budget_exhausted: Callable[[], bool] | None = None,
        scene_cache: Any | None = None,
        input_queue: queue.Queue[str | None] | None = None,
        dashboard_interaction: Any | None = None,
        cancel_controller: PlannerCancelController | None = None,
    ) -> PlannerResult:
        """Execute the driver loop under :class:`PlannerCancelController`."""
        controller = (
            cancel_controller
            if cancel_controller is not None
            else (
                self._cancel_controller
                if self._cancel_controller is not None
                else PlannerCancelController()
            )
        )
        sink = self.event_sink
        stopped = False

        def _stop_once(reason: str) -> None:
            nonlocal stopped
            if not stopped:
                stopped = True
                sink.on_stop(reason)

        async def _loop() -> PlannerResult:
            effective_prompt = self.driver.prepare_system_prompt(
                system_prompt, self.backend
            )
            turn = 0

            def _ctx() -> StepContext:
                return StepContext(
                    system_prompt=effective_prompt,
                    user_message=user_message,
                    toolkit=toolkit,
                    max_turns=max_turns,
                    turn=turn,
                    budget_exhausted=budget_exhausted,
                    scene_cache=scene_cache,
                    event_sink=sink,
                    cancel_controller=controller,
                    input_queue=input_queue,
                    dashboard_interaction=dashboard_interaction,
                )

            on_start = getattr(self.driver, "on_start", None)
            if callable(on_start):
                start_outcome: StepOutcome | None = await on_start(_ctx(), self.backend)
                if start_outcome is not None and start_outcome.stop_reason is not None:
                    _stop_once(start_outcome.stop_reason)
                    return self._finalize(
                        outcome=start_outcome,
                        stop_reason=start_outcome.stop_reason,
                        error=start_outcome.error,
                    )

            should_stop = getattr(self.driver, "should_stop", None)
            submit_step = getattr(self.driver, "submit_step", None)
            submit_options = getattr(self.driver, "submit_options", None)
            outcome: StepOutcome | None = None
            while True:
                ctx = _ctx()
                if callable(should_stop):
                    pre_stop: StepOutcome | None = should_stop(ctx)
                    if pre_stop is not None and pre_stop.stop_reason is not None:
                        outcome = pre_stop
                        break

                request = await self.driver.before_step(ctx, self.backend)
                if callable(submit_step):
                    result = await submit_step(ctx, request, self.backend)
                else:
                    opts: Mapping[str, Any] = (
                        submit_options(ctx, self.backend)
                        if callable(submit_options)
                        else {}
                    )
                    extra_kwargs = dict(opts.get("kwargs") or {})
                    result = await self.backend.submit(
                        request,
                        tools=opts.get("tools", getattr(self.driver, "tools", ())),
                        tool_choice=opts.get(
                            "tool_choice", getattr(self.driver, "tool_choice", None)
                        ),
                        tool_gate=opts.get(
                            "tool_gate", getattr(self.driver, "tool_gate", None)
                        ),
                        capture=opts.get(
                            "capture", getattr(self.driver, "capture", None)
                        ),
                        **extra_kwargs,
                    )
                sink.on_response(turn + 1, result)
                outcome = await self.driver.execute_step(result, toolkit)
                sink.on_tool_result(turn + 1, outcome)
                if outcome.retry_step:
                    continue
                turn += 1
                if outcome.stop_reason is not None:
                    break

            stop_reason = (
                outcome.stop_reason
                if outcome is not None and outcome.stop_reason is not None
                else "request_limit"
            )
            _stop_once(stop_reason)
            return self._finalize(
                outcome=outcome,
                stop_reason=stop_reason,
                error=None if outcome is None else outcome.error,
            )

        try:
            return await controller.run(_loop())
        except InternalCancelError as exc:
            self._notify_abort()
            reason = str(exc) or "cancelled"
            _stop_once("cancelled")
            return self._cancelled_result(reason)
        except asyncio.CancelledError:
            self._notify_abort()
            _stop_once("cancelled")
            raise
        finally:
            on_finish = getattr(self.driver, "on_finish", None)
            if callable(on_finish):
                on_finish()
