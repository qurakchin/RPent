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

"""Code-cell execution driver for ``ContextPlanner`` (RFC #559)."""

from __future__ import annotations

import asyncio
import queue
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rpent.planner._watchers import (
    _start_dashboard_interaction_watcher,
    _start_input_queue_watcher,
    _stop_watcher,
)
from rpent.planner.backends.base import (
    BackendResult,
    CaptureHook,
    DeferredTraceCaptureProtocol,
    PlannerBackend,
)
from rpent.planner.context.reconstructed_history import ReconstructedHistoryStrategy
from rpent.planner.context.strategy import (
    BaseContextStrategy,
    ExecutionLimits,
    Request,
    TokenBudget,
    TurnContext,
    validate_request,
)
from rpent.planner.context.types import (
    DEFAULT_MAX_CELLS,
    DEFAULT_MAX_INPUT_TOKENS,
    PYTHON_TOOL_NAME,
    HistoryStore,
    ObservationSnapshot,
)
from rpent.planner.context_planner import StepContext, StepOutcome
from rpent.planner.events import NullPlannerEventSink, PlannerEventSink
from rpent.planner.gate import _ToolGate
from rpent.planner.observation import collect_observation
from rpent.planner.policy_tools import (
    StatelessCodePolicyTools,
    _execute_python_cell_safely,
    summarize_cell_tool_result,
)
from rpent.planner.retry import (
    DEFAULT_TURN_RETRIES,
    DEFAULT_TURN_TIMEOUT_S,
    _RetryBudget,
    run_turn_with_retries,
)
from rpent.planner.stop import build_stop_info
from rpent.prompt.stateless_code import (
    PROTECTED_SECTION_RE,
    adapt_stateless_system_prompt,
)
from rpent.tools.base import ToolResult
from rpent.utils.logging import get_logger

if TYPE_CHECKING:
    from rpent.dashboard.interaction import DashboardInteractionPort

logger = get_logger("planner.code_cell_driver")

DEFAULT_MAX_NO_CODE_RETRIES = 3


def _build_default_strategy() -> ReconstructedHistoryStrategy:
    """Instantiate ``ReconstructedHistoryStrategy`` with ``PROTECTED_SECTION_RE``."""
    return ReconstructedHistoryStrategy(protected_section_re=PROTECTED_SECTION_RE)


def _no_code_retry_instruction(submission_tool_name: str) -> str:
    return (
        f"Your previous response did not call the `{submission_tool_name}` tool. "
        f"You MUST call `{submission_tool_name}(code=...)` with one complete Python cell. "
        "If the task is already finished or cannot be completed, call "
        f"`robo.finish(...)` inside a `{submission_tool_name}(code=...)` cell."
    )


class _CodeCellDriver:
    """Drive single-cell-per-turn stateless code-policy execution for ``ContextPlanner``.

    Responsibilities:
    - Adapt system prompts with ``adapt_stateless_system_prompt`` and backend hints.
    - Collect live observations via :func:`collect_observation` and build/validate
      requests using ``BaseContextStrategy``.
    - Manage ``_ToolGate``, transient retries (``rpent.planner.retry``), truncation
      retry budgets, and TUI/Dashboard cancellation watchers (``_watchers.py``).
    - Execute accepted code via :class:`StatelessCodePolicyTools` under deferred
      ``ToolCallCapture.bind()``, update ``HistoryStore``/``memo``, emit events via
      :class:`PlannerEventSink`, and finalize ``CaptureHook`` cleanly in ``finally``.
    """

    def __init__(
        self,
        *,
        strategy: BaseContextStrategy | None = None,
        context_window: int = DEFAULT_MAX_INPUT_TOKENS,
        planner_timeout_s: float | None = None,
        turn_timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
        max_turn_retries: int = DEFAULT_TURN_RETRIES,
        max_no_code_retries: int = DEFAULT_MAX_NO_CODE_RETRIES,
        no_images: bool = False,
        output_dir: str | Path | None = None,
        event_sink: PlannerEventSink | None = None,
        capture: CaptureHook | None = None,
        capture_factory: Callable[[Any, str], CaptureHook | None] | None = None,
    ) -> None:
        self.strategy: BaseContextStrategy = (
            strategy if strategy is not None else _build_default_strategy()
        )
        self.context_window = int(context_window)
        self.planner_timeout_s = planner_timeout_s
        self.turn_timeout_s = float(turn_timeout_s)
        self.max_turn_retries = max(0, int(max_turn_retries))
        self.max_no_code_retries = max(0, int(max_no_code_retries))
        self.no_images = bool(no_images)
        self.output_dir = Path(output_dir) if output_dir is not None else None
        self.event_sink: PlannerEventSink = (
            event_sink if event_sink is not None else NullPlannerEventSink()
        )
        self.capture: CaptureHook | None = capture
        self._explicit_capture = capture
        self._capture_factory = capture_factory
        self.history: HistoryStore = HistoryStore()
        self.memo: dict[str, Any] = {}
        self.no_code_retries: int = 0
        self.extra_instruction: str | None = None
        self.turn: int = 0
        self.gate: _ToolGate | None = None
        self._stop_event: threading.Event | None = None
        self._retry_budget: _RetryBudget | None = None
        self._q_stop: threading.Event | None = None
        self._q_thread: threading.Thread | None = None
        self._d_stop: threading.Event | None = None
        self._d_thread: threading.Thread | None = None
        self._capture_finalized = False
        self._observation_stop: StepOutcome | None = None

    async def on_start(
        self, ctx: StepContext, backend: PlannerBackend
    ) -> StepOutcome | None:
        """Reset per-run state, bind ``CaptureHook``, and start watchers."""
        del backend
        self._stop_event = threading.Event()
        self._capture_finalized = False
        self._observation_stop = None
        self.history = HistoryStore()
        self.memo = {}
        self.no_code_retries = 0
        self.extra_instruction = None
        self.turn = 0
        self.gate = None
        self._retry_budget = _RetryBudget(
            wall_timeout_s=self.planner_timeout_s,
            turn_timeout_s=self.turn_timeout_s,
            max_retries=self.max_turn_retries,
        )
        self.capture = self._explicit_capture
        if self.capture is None and self._capture_factory is not None:
            env_state = getattr(ctx.toolkit, "optional_state", None)
            self.capture = self._capture_factory(env_state, uuid.uuid4().hex)
        if ctx.input_queue is not None or ctx.dashboard_interaction is not None:
            controller = ctx.cancel_controller

            def _cancel() -> None:
                if controller is not None:
                    controller.cancel_internal("cancelled")

            self.start_watchers(
                stop_event=self._stop_event,
                on_cancel=_cancel,
                input_queue=ctx.input_queue,
                dashboard_interaction=ctx.dashboard_interaction,
            )
        return None

    async def submit_step(
        self, ctx: StepContext, request: Request, backend: PlannerBackend
    ) -> BackendResult:
        """Submit ``request`` through retry budget, returning terminal error result if exhausted."""
        if self._observation_stop is not None:
            # Relay terminal observation outcomes across before_step -> submit_step ->
            # execute_step without altering _ModeDriver.before_step's Request return type.
            obs_stop = self._observation_stop
            self._observation_stop = None
            return BackendResult(extra_metadata={"_observation_stop_outcome": obs_stop})
        result, stop_reason, error, retries = await self.submit_with_retries(
            request,
            backend,
            toolkit=ctx.toolkit,
            turn=ctx.turn,
            retry_budget=self._retry_budget,
        )
        if result is not None:
            return result
        return BackendResult(
            error=error,
            extra_metadata={
                "terminal_stop_reason": stop_reason or "planner_error",
                "retries": retries,
            },
        )

    def on_finish(self) -> None:
        """Stop watchers and finalize capture at loop exit."""
        if self._stop_event is not None:
            self._stop_event.set()
        self.stop_watchers()
        self.finalize_capture()

    def prepare_system_prompt(self, raw: str, backend: PlannerBackend) -> str:
        """Apply strategy adaptation and transport-specific stateless code rules."""
        strategy_prompt = self.strategy.adapt_system_prompt(raw)
        return adapt_stateless_system_prompt(
            strategy_prompt,
            transport=backend.transport_name,
            python_tool_format=backend.requires_auto_tool_choice,
        )

    def ensure_gate(self, toolkit: Any) -> _ToolGate:
        """Create or return the ``_ToolGate`` bound to ``toolkit``."""
        if self.gate is None:
            self.gate = _ToolGate(toolkit)
        return self.gate

    def start_watchers(
        self,
        *,
        stop_event: threading.Event,
        on_cancel: Callable[[], None],
        input_queue: queue.Queue[str | None] | None = None,
        dashboard_interaction: DashboardInteractionPort | None = None,
        on_interrupt_claimed: Callable[[], None] | None = None,
    ) -> None:
        """Start concurrent TUI/stdin and Dashboard cancellation watchers."""
        if input_queue is not None:
            self._q_stop, self._q_thread = _start_input_queue_watcher(
                input_queue,
                stop_event=stop_event,
                on_cancel=on_cancel,
            )
        if dashboard_interaction is not None:
            self._d_stop, self._d_thread = _start_dashboard_interaction_watcher(
                dashboard_interaction,
                stop_event=stop_event,
                on_cancel=on_cancel,
                on_interrupt_claimed=on_interrupt_claimed,
            )

    def stop_watchers(self) -> None:
        """Signal and join active TUI/Dashboard cancellation watchers."""
        _stop_watcher(self._q_stop, self._q_thread)
        _stop_watcher(self._d_stop, self._d_thread)
        self._q_stop = self._q_thread = None
        self._d_stop = self._d_thread = None

    async def before_step(self, ctx: Any, backend: PlannerBackend) -> Request:
        """Collect observation and construct a validated ``Request`` for one turn."""
        self._observation_stop = None
        if isinstance(ctx, TurnContext):
            turn_ctx = ctx
        else:
            toolkit = getattr(ctx, "toolkit", None)
            snapshot = getattr(ctx, "observation", None)
            if snapshot is None and toolkit is not None:
                snapshot = await asyncio.to_thread(
                    collect_observation, toolkit, no_images=self.no_images
                )
            elif snapshot is None:
                snapshot = ObservationSnapshot(state=None, text="No environment state.")
            obs_stop = _check_observation_stop(snapshot)
            if obs_stop is not None:
                self._observation_stop = obs_stop
                return Request(system="", items=())
            limits = self._resolve_limits(ctx, toolkit)
            raw_sys = str(getattr(ctx, "system_prompt", "") or "")
            turn = int(getattr(ctx, "turn", self.turn))
            self.turn = turn
            turn_ctx = TurnContext(
                turn=turn,
                task_prompt=str(
                    getattr(ctx, "task_prompt", None)
                    or getattr(ctx, "user_message", "")
                    or ""
                ),
                system_prompt=raw_sys
                if isinstance(ctx, StepContext)
                else self.prepare_system_prompt(raw_sys, backend),
                events=getattr(ctx, "events", self.history),
                observation=snapshot,
                limits=limits,
                budget=TokenBudget(
                    window=int(getattr(ctx, "context_window", self.context_window))
                ),
                extra_instruction=getattr(
                    ctx, "extra_instruction", self.extra_instruction
                ),
                output_dir=getattr(ctx, "output_dir", self.output_dir),
                memo=getattr(toolkit, "memo", self.memo)
                if toolkit is not None
                else self.memo,
            )
        request = self.strategy.build_request(turn_ctx)
        validate_request(request, max_input_tokens=turn_ctx.budget.window)
        return request

    def _resolve_limits(self, ctx: Any, toolkit: Any) -> ExecutionLimits:
        existing = getattr(ctx, "limits", None)
        if isinstance(existing, ExecutionLimits):
            return existing
        raw_limits = getattr(toolkit, "execution_limits", {}) or {}
        return ExecutionLimits(
            max_turns=int(getattr(ctx, "max_turns", DEFAULT_MAX_CELLS)),
            code_timeout_s=float(raw_limits.get("timeout_s", 60.0)),
            code_max_calls=int(raw_limits.get("max_act_calls", 16)),
            wall_timeout_s=getattr(ctx, "wall_timeout_s", self.planner_timeout_s),
        )

    async def submit_with_retries(
        self,
        request: Request,
        backend: PlannerBackend,
        *,
        toolkit: Any,
        turn: int,
        next_cell_index: int | None = None,
        retry_budget: _RetryBudget | None = None,
        tools: Sequence[Any] = (),
        tool_choice: str | None = None,
        capture: CaptureHook | None = None,
    ) -> tuple[BackendResult | None, str | None, str | None, int]:
        """Submit ``request`` through ``backend`` with ``_ToolGate``, capture, and retries."""
        gate = self.ensure_gate(toolkit)
        eff_capture = capture if capture is not None else self.capture
        eff_budget = (
            retry_budget
            if retry_budget is not None
            else _RetryBudget(
                wall_timeout_s=self.planner_timeout_s,
                turn_timeout_s=self.turn_timeout_s,
                max_retries=self.max_turn_retries,
            )
        )
        eff_cell_index = (
            self.history.cell_count + 1 if next_cell_index is None else next_cell_index
        )
        eff_tool_choice = (
            "auto"
            if tool_choice is None and backend.requires_auto_tool_choice
            else tool_choice
        )

        async def _attempt(attempt_timeout_s: float | None) -> BackendResult:
            gate.begin_turn(turn=turn, next_cell_index=eff_cell_index)
            return await backend.submit(
                request,
                tools=tools,
                tool_choice=eff_tool_choice,
                tool_gate=gate,
                capture=eff_capture,
                timeout_s=attempt_timeout_s,
            )

        return await run_turn_with_retries(
            _attempt,
            budget=eff_budget,
            turn=turn,
            has_executed_cells=self.history.cell_count > 0,
        )

    def handle_no_code(
        self,
        result: BackendResult,
        *,
        turn: int,
        submission_tool_name: str = PYTHON_TOOL_NAME,
    ) -> StepOutcome:
        """Apply no-code / ``response_truncated`` retry budget rules."""
        if result.text:
            self.history.append_note(turn, result.text)
        self.no_code_retries += 1
        if self.no_code_retries > self.max_no_code_retries:
            is_truncated = result.no_code_reason == "response_truncated"
            reason = "response_truncated" if is_truncated else "no_code_budget"
            detail = (
                result.error or "model response truncated"
                if is_truncated
                else f"model produced no python cell after {self.max_no_code_retries} retries"
            )
            return StepOutcome(
                stop_reason=reason,
                stop_info=build_stop_info(reason=reason, detail=detail),
                error=detail,
            )
        instruction = _no_code_retry_instruction(submission_tool_name)
        self.extra_instruction = instruction
        return StepOutcome(
            retry_step=True,
            metadata={"extra_instruction": instruction},
        )

    def submit_options(
        self, ctx: StepContext, backend: PlannerBackend
    ) -> Mapping[str, Any]:
        """Provide ``_ToolGate``, ``CaptureHook``, and timeout kwargs to ``backend.submit()``."""
        gate = self.ensure_gate(ctx.toolkit)
        gate.begin_turn(turn=ctx.turn, next_cell_index=self.history.cell_count + 1)
        tool_choice = "auto" if backend.requires_auto_tool_choice else None
        return {
            "tool_choice": tool_choice,
            "tool_gate": gate,
            "capture": self.capture,
            "kwargs": {"timeout_s": self.turn_timeout_s},
        }

    def should_stop(self, ctx: StepContext) -> StepOutcome | None:
        """Enforce uncertain execution state and max cell turns before issuing the next call."""
        if getattr(ctx.toolkit, "execution_uncertain", False):
            detail = "robot execution state became uncertain"
            return StepOutcome(
                stop_reason="execution_state_unknown",
                stop_info=build_stop_info(
                    reason="execution_state_unknown",
                    detail=detail,
                    execution_certain=False,
                ),
                error=detail,
            )
        if ctx.turn >= ctx.max_turns:
            detail = f"reached max turns ({ctx.max_turns})"
            return StepOutcome(
                stop_reason="request_limit",
                stop_info=build_stop_info(reason="request_limit", detail=detail),
                error=None,
            )
        return None

    def on_abort(self) -> None:
        """Stop watchers and finalize capture on cancellation."""
        self.stop_watchers()
        if self.gate is not None:
            self.gate.abort_accepted_capture()
        self.finalize_capture(skip_reason="cancelled")

    def finalize_result(
        self,
        *,
        outcome: StepOutcome | None,
        stop_reason: str,
        error: str | None,
    ) -> Any:
        """Build the final ``PlannerResult`` for code-cell execution."""
        from rpent.planner.base import PlannerResult

        stop_info = (
            outcome.stop_info
            if outcome is not None and outcome.stop_info is not None
            else build_stop_info(reason=stop_reason, detail=error)
        )
        stats: dict[str, Any] = {
            "cells_executed": self.history.cell_count,
            "act_calls": self.history.total_act_calls,
        }
        if isinstance(self.capture, DeferredTraceCaptureProtocol):
            stats.update(dict(self.capture.extra_metadata()))
        return PlannerResult(
            finish_result=None if outcome is None else outcome.finish_result,
            stop_reason=stop_reason,
            stop_info=stop_info,
            error=error,
            stats=stats,
        )

    async def execute_step(self, result: BackendResult, toolkit: Any) -> StepOutcome:
        """Execute accepted Python code on host and return the normalized ``StepOutcome``."""
        obs_stop = result.extra_metadata.get("_observation_stop_outcome")
        if isinstance(obs_stop, StepOutcome):
            self.finalize_capture(skip_reason=obs_stop.stop_reason)
            return obs_stop
        terminal_stop = result.extra_metadata.get("terminal_stop_reason")
        if terminal_stop is not None:
            reason = str(terminal_stop)
            detail = result.error or reason
            self.finalize_capture(skip_reason=reason)
            return StepOutcome(
                stop_reason=reason,
                stop_info=build_stop_info(reason=reason, detail=detail),
                error=detail if reason != "finish" else None,
            )
        if result.is_cancelled:
            detail = result.error or "cancelled"
            self.finalize_capture(skip_reason="cancelled")
            return StepOutcome(
                stop_reason="cancelled",
                stop_info=build_stop_info(
                    reason="cancelled",
                    detail=detail,
                    execution_certain=False,
                    process_interrupted=True,
                ),
                error=detail,
            )
        if result.is_context_overflow:
            detail = result.error or "token_window_exceeded"
            self.finalize_capture(skip_reason="token_window_exceeded")
            return StepOutcome(
                stop_reason="token_window_exceeded",
                stop_info=build_stop_info(
                    reason="token_window_exceeded", detail=detail
                ),
                error=detail,
            )
        gate = self.gate
        code = (
            gate.accepted_code
            if gate is not None and gate.accepted_code is not None
            else result.accepted_code
        )
        if not code:
            if result.error is not None and result.no_code_reason is None:
                detail = result.error
                self.finalize_capture(skip_reason="planner_error")
                return StepOutcome(
                    stop_reason="planner_error",
                    stop_info=build_stop_info(reason="planner_error", detail=detail),
                    error=detail,
                )
            return self.handle_no_code(result, turn=self.turn)

        self.no_code_retries = 0
        self.extra_instruction = None
        self.event_sink.emit_transcript(
            {"type": "tool_call", "tool": PYTHON_TOOL_NAME, "args": {"code": code}}
        )

        if isinstance(toolkit, StatelessCodePolicyTools):
            toolkit.begin_turn(self.turn)

        tool_capture = gate.accepted_tool_capture if gate is not None else None
        tool_result: Any = None
        cell_error: str | None = None
        cleanup_complete = True
        stop_reason: str | None = None
        stop_detail: str | None = None
        finish_result: Mapping[str, Any] | None = None
        execution_certain: bool = True

        try:
            tool_result = await _execute_python_cell_safely(
                toolkit,
                code,
                tool_capture=tool_capture,
                on_cleanup_error=lambda: None,
            )
        except Exception as exc:
            logger.warning("Python cell execution raised: %s", exc)
            cell_error = f"{type(exc).__name__}: {exc}"
        finally:
            record = self._record_cell_if_new(toolkit, assistant_text=result.text)
            if isinstance(toolkit, StatelessCodePolicyTools):
                self.memo = dict(toolkit.memo)
            if gate is not None and tool_capture is not None:
                gate.abort_accepted_capture()
            self.event_sink.emit_transcript(
                {
                    "type": "tool_result",
                    "tool": PYTHON_TOOL_NAME,
                    "result": summarize_cell_tool_result(
                        record, fallback_error=cell_error
                    ),
                }
            )
            if self.capture is not None and not self._capture_finalized:
                if getattr(toolkit, "execution_uncertain", False):
                    self.finalize_capture(skip_reason="execution_state_unknown")

        if record is not None and record.stop_reason == "error" and cell_error is None:
            cell_error = record.error or "cell execution error"

        tool_error_code, tool_error_detail = _extract_tool_error(tool_result)
        if cell_error is None and tool_error_code not in {
            None,
            "tool_limit",
            "tool_cancelled",
            "already_finished",
        }:
            cell_error = tool_error_detail

        uncertain = bool(getattr(toolkit, "execution_uncertain", False))
        toolkit_finish = getattr(toolkit, "finish_result", None)
        if tool_error_code == "tool_limit":
            stop_reason, stop_detail = "tool_limit", tool_error_detail
        elif tool_error_code == "tool_cancelled":
            stop_reason = "cancelled"
            stop_detail = tool_error_detail or "cancelled during cell execution"
            execution_certain = not uncertain
        elif tool_error_code == "already_finished":
            if toolkit_finish is not None:
                stop_reason, finish_result = "finish", dict(toolkit_finish)
            else:
                stop_reason, stop_detail = "already_finished", tool_error_detail
        elif cell_error is not None:
            stop_reason = "execution_state_unknown" if uncertain else "planner_error"
            stop_detail = cell_error
        elif toolkit_finish is not None:
            stop_reason, finish_result = "finish", dict(toolkit_finish)
        elif record is not None and record.stop_reason == "interrupted":
            stop_reason = "cancelled"
            stop_detail = record.error or "interrupted during cell execution"
            execution_certain = not uncertain
        elif uncertain:
            stop_reason = "execution_state_unknown"
            stop_detail = (
                record.error if record is not None and record.error else None
            ) or "robot execution state became uncertain"

        if stop_reason is not None:
            self.event_sink.emit_status(
                f"Code-cell driver stopping: {stop_reason}",
                level="warning" if stop_reason != "finish" else "info",
                phase="code_cell",
            )
            self.finalize_capture(skip_reason=stop_reason)

        stop_info = (
            build_stop_info(
                reason=stop_reason,
                detail=stop_detail,
                execution_certain=execution_certain,
                cleanup_complete=cleanup_complete,
            )
            if stop_reason is not None
            else None
        )
        return StepOutcome(
            stop_reason=stop_reason,
            stop_info=stop_info,
            error=stop_detail if stop_reason not in {None, "finish"} else None,
            finish_result=finish_result,
            tool_results=(tool_result,) if tool_result is not None else (),
            metadata={"record": record} if record is not None else {},
        )

    def _record_cell_if_new(
        self, toolkit: Any, *, assistant_text: str | None = None
    ) -> Any:
        if not isinstance(toolkit, StatelessCodePolicyTools):
            return None
        record = toolkit.last_cell_record
        if record is None or any(existing is record for existing in self.history.cells):
            return record
        if assistant_text and not record.assistant_note:
            record.assistant_note = assistant_text
        self.history.append_cell(record)
        return record

    def finalize_capture(self, *, skip_reason: str | None = None) -> Mapping[str, Any]:
        """Finalize deferred capture at most once."""
        if (
            not isinstance(self.capture, DeferredTraceCaptureProtocol)
            or self._capture_finalized
        ):
            return {}
        self._capture_finalized = True
        try:
            return self.capture.finalize(skip_reason=skip_reason)
        except Exception as exc:
            logger.warning("CaptureHook.finalize() failed: %s", exc)
            return {}


def _check_observation_stop(snapshot: ObservationSnapshot) -> StepOutcome | None:
    """Map terminal observation flags (cancelled / native_finish / is_error) to ``StepOutcome``."""
    if snapshot.cancelled:
        detail = "cancelled during observation"
        return StepOutcome(
            stop_reason="cancelled",
            stop_info=build_stop_info(
                reason="cancelled",
                detail=detail,
                execution_certain=not snapshot.execution_uncertain,
                process_interrupted=True,
            ),
            error=detail,
        )
    if snapshot.native_finish is not None:
        reason = snapshot.native_stop_reason or "finish"
        finish_result = dict(snapshot.native_finish)
        detail = str(finish_result.get("summary") or "") or None
        return StepOutcome(
            stop_reason=reason,
            stop_info=build_stop_info(reason=reason, detail=detail),
            finish_result=finish_result,
        )
    if snapshot.is_error:
        reason = (
            "execution_state_unknown" if snapshot.execution_uncertain else "host_error"
        )
        detail = snapshot.error or "observation failed"
        return StepOutcome(
            stop_reason=reason,
            stop_info=build_stop_info(
                reason=reason,
                detail=detail,
                execution_certain=not snapshot.execution_uncertain,
            ),
            error=detail,
        )
    return None


def _extract_tool_error(tool_result: Any) -> tuple[str | None, str | None]:
    if not (
        isinstance(tool_result, ToolResult)
        and isinstance(tool_result.data, dict)
        and (
            tool_result.is_error
            or "error" in tool_result.data
            or "code" in tool_result.data
        )
    ):
        return None, None
    raw_code = tool_result.data.get("code")
    raw_error = tool_result.data.get("error")
    code = str(raw_code) if raw_code is not None else None
    detail = str(raw_error or f"python tool returned error (code={code!r})")
    return code, detail
