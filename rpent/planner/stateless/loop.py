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

"""Unified async stateless code-policy planner loop for API and Codex backends."""

from __future__ import annotations

import asyncio
import contextlib
import math
import queue
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rpent.dashboard.events import (
    DashboardEventSink,
    NullDashboardEventSink,
    TranscriptEvent,
    UsageEvent,
)
from rpent.planner.base import (
    Planner,
    PlannerCancellation,
    PlannerResult,
    cancel_and_wait,
    run_planner_loop,
)
from rpent.planner.stateless.artifacts import StatelessArtifacts, build_stop_info
from rpent.planner.stateless.contracts import (
    DEFAULT_MAX_CELLS,
    DEFAULT_MAX_INPUT_TOKENS,
    PYTHON_TOOL_NAME,
    BackendTurnResult,
    InputTokenBudgetExceeded,
    StatelessBackend,
)
from rpent.planner.stateless.history import (
    HistoryStore,
    render_history_first_prompt_parts,
)
from rpent.planner.stateless.observation import (
    ObservationCollector,
    ObservationSnapshot,
)
from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools
from rpent.planner.stateless.retry import (
    DEFAULT_TURN_RETRIES,
    DEFAULT_TURN_TIMEOUT_S,
    RetryBudget,
    RetryStats,
    WallBudgetExhaustedError,
    run_with_transient_retries,
)
from rpent.planner.stop import STOP_REASON_CATEGORIES
from rpent.tools.base import ToolResult
from rpent.tools.toolkit import Toolkit
from rpent.utils.logging import get_logger

if TYPE_CHECKING:
    from rpent.dashboard.interaction import DashboardInteractionPort
    from rpent.planner.model_settings import ModelRequestOverrides

logger = get_logger("stateless.loop")

DEFAULT_MAX_NO_CODE_RETRIES = 3

_NO_CODE_RETRY_INSTRUCTION = (
    "Your previous response did not call the `python` tool. "
    "You MUST call `python(code=...)` with one complete Python cell. "
    "If the task is already finished or cannot be completed, call "
    "`robo.finish(status=..., summary=...)` inside a `python(code=...)` cell."
)


class _RetryableBackendError(RuntimeError):
    """Internal wrapper turning a retryable ``BackendTurnResult`` into an exception."""

    def __init__(self, result: BackendTurnResult) -> None:
        self.result = result
        super().__init__(result.error or "retryable backend error")


@dataclass
class _RunTotals:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0
    requests: int = 0
    turns: int = 0
    usage_observed: bool = False
    messages: list[dict[str, Any]] = field(default_factory=list)

    def accumulate(self, turn_result: BackendTurnResult) -> None:
        inp = int(turn_result.input_tokens or 0)
        cached = int(turn_result.cached_input_tokens or 0)
        out = int(turn_result.output_tokens or 0)
        reasoning = int(turn_result.reasoning_output_tokens or 0)
        reqs = int(turn_result.requests or 0)
        self.input_tokens += inp
        self.cached_input_tokens += cached
        self.output_tokens += out
        self.reasoning_output_tokens += reasoning
        self.requests += reqs
        if (
            inp > 0
            or cached > 0
            or out > 0
            or reasoning > 0
            or reqs > 0
            or bool(turn_result.metadata.get("usage_observed"))
        ):
            self.usage_observed = True


@dataclass
class _SolveState:
    started: float
    stop_event: threading.Event
    totals: _RunTotals
    history: HistoryStore
    retry_stats: RetryStats
    artifacts: StatelessArtifacts
    budget: RetryBudget
    collector: ObservationCollector
    effective_system_prompt: str
    stop_reason: str = "completed"
    stop_detail: str | None = None
    error_msg: str | None = None
    execution_certain: bool = True
    cleanup_complete: bool = True
    allow_new_session: bool = True
    process_interrupted: bool = False
    finish_result: dict[str, Any] | None = None
    no_code_retries: int = 0
    extra_instruction: str | None = None
    turn: int = 0
    done: bool = False


def _start_input_queue_watcher(
    input_queue: queue.Queue[str | None],
    *,
    stop_event: threading.Event,
    on_cancel: Any,
) -> tuple[threading.Event, threading.Thread]:
    """Watch stdin/TUI queue for EOF (``None``) or ``/interrupt`` emergency stop."""
    watcher_stop = threading.Event()

    def _watch() -> None:
        while not watcher_stop.is_set() and not stop_event.is_set():
            try:
                item = input_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if item is None or item.strip().lower() in {"/interrupt", "/stop", "/cancel"}:
                on_cancel()
                return
            logger.info(
                "Stateless mode ignores interactive follow-up input %r; "
                "use /interrupt or EOF to cancel.",
                item[:64],
            )

    thread = threading.Thread(
        target=_watch,
        name="stateless-input-watcher",
        daemon=True,
    )
    thread.start()
    return watcher_stop, thread


def _start_dashboard_interaction_watcher(
    dashboard_interaction: DashboardInteractionPort,
    *,
    stop_event: threading.Event,
    on_cancel: Any,
) -> tuple[threading.Event, threading.Thread | None]:
    """Watch Dashboard interaction port for stop, replacement, or interrupt signals."""
    watcher_stop = threading.Event()

    def _should_cancel() -> bool:
        if getattr(dashboard_interaction, "task_replacement_requested", False):
            return True
        if getattr(dashboard_interaction, "task_finalization_cancelled", False):
            return True
        if getattr(dashboard_interaction, "planner_activity", None) == "ended":
            return True
        if getattr(dashboard_interaction, "interrupt_requested", False):
            return True
        claim_interrupt = getattr(
            dashboard_interaction, "claim_interrupt_request", None
        )
        if callable(claim_interrupt) and claim_interrupt():
            complete_interrupt = getattr(
                dashboard_interaction, "complete_interrupt", None
            )
            if callable(complete_interrupt):
                with contextlib.suppress(Exception):
                    complete_interrupt()
            return True
        return False

    def _watch() -> None:
        version = getattr(dashboard_interaction, "interaction_version", 0)
        while not watcher_stop.is_set() and not stop_event.is_set():
            if _should_cancel():
                on_cancel()
                return
            wait_fn = getattr(
                dashboard_interaction, "wait_for_interaction_change", None
            )
            if callable(wait_fn):
                try:
                    version = wait_fn(version, timeout=0.1)
                except TypeError:
                    try:
                        version = wait_fn(version, 0.1)
                    except Exception:
                        watcher_stop.wait(0.1)
                except Exception:
                    watcher_stop.wait(0.1)
            else:
                watcher_stop.wait(0.1)

    if _should_cancel():
        on_cancel()
        return watcher_stop, None

    thread = threading.Thread(
        target=_watch,
        name="stateless-dashboard-watcher",
        daemon=True,
    )
    thread.start()
    return watcher_stop, thread


def _call_resume_calls(policy_tools: Any, timeout_s: float | None) -> bool:
    """Invoke ``policy_tools.resume_calls(timeout_s)`` with 0-arg mock compatibility."""
    resume_fn = getattr(policy_tools, "resume_calls", None)
    if not callable(resume_fn):
        return True
    try:
        res = resume_fn(timeout_s)
    except TypeError:
        res = resume_fn()
    return True if res is None else bool(res)


async def _execute_python_cell_safely(
    policy_tools: StatelessCodePolicyTools,
    code: str,
    *,
    tool_capture: Any = None,
) -> Any:
    """Execute one ``python`` cell in a worker thread with bounded cancel drain.

    On cancellation (including a second ``CancelledError`` during cleanup),
    drains active robot calls via ``cancel_and_wait``, marks the worker unreaped
    if drain does not complete, and finishes ``tool_capture`` before re-raising.
    """

    def _run_cell() -> Any:
        if tool_capture is None:
            return policy_tools.execute_tool(PYTHON_TOOL_NAME, {"code": code})
        with tool_capture.bind():
            try:
                res = policy_tools.execute_tool(PYTHON_TOOL_NAME, {"code": code})
            except BaseException as exc:
                if not tool_capture.finished:
                    tool_capture.finish("failed", f"{type(exc).__name__}: {exc}")
                raise
            if not tool_capture.finished:
                tool_capture.finish("completed", None)
            return res

    worker = asyncio.create_task(asyncio.to_thread(_run_cell))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        drained = False
        try:
            try:
                drained = await cancel_and_wait(policy_tools.cancel_active_and_wait)
            except BaseException:
                drained = False
            if drained:
                try:
                    done, _ = await asyncio.wait((worker,), timeout=2.0)
                    if worker in done:
                        with contextlib.suppress(BaseException):
                            worker.result()
                    else:
                        drained = False
                except BaseException:
                    drained = False
        finally:
            if not drained:
                policy_tools.mark_worker_unreaped()
            if tool_capture is not None and not tool_capture.finished:
                tool_capture.finish(
                    "cancelled", "Cancelled during Python cell execution."
                )
        raise


def _summarize_cell_tool_result(
    record: Any | None, *, fallback_error: str | None = None
) -> str:
    if record is not None:
        summary = f"cell_{record.cell_id:06d} status={record.stop_reason}"
        if record.calls:
            summary += f" calls={len(record.calls)}"
        if record.error:
            summary += f" error={record.error}"
        return summary
    if fallback_error:
        return f"error={fallback_error}"
    return "completed"


class StatelessCodeLoop(Planner):
    """Unified outer state machine driving any async ``StatelessBackend``."""

    def __init__(
        self,
        backend: StatelessBackend,
        *,
        context_window: int | None = None,
        planner_timeout_s: float | None = None,
        turn_timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
        max_turn_retries: int = DEFAULT_TURN_RETRIES,
        max_no_code_retries: int = DEFAULT_MAX_NO_CODE_RETRIES,
        no_images: bool = False,
        output_dir: str | Path | None = None,
        dashboard_events: DashboardEventSink | None = None,
        include_pixel_source: bool = True,
    ) -> None:
        if context_window is not None and context_window < 1:
            raise ValueError("context_window must be positive")
        if planner_timeout_s is not None and (
            not math.isfinite(planner_timeout_s) or planner_timeout_s <= 0
        ):
            raise ValueError("planner_timeout_s must be finite and positive")
        self.backend = backend
        self.context_window = (
            DEFAULT_MAX_INPUT_TOKENS if context_window is None else int(context_window)
        )
        self.planner_timeout_s = planner_timeout_s
        self.turn_timeout_s = float(turn_timeout_s)
        self.max_turn_retries = max(0, int(max_turn_retries))
        self.max_no_code_retries = max(0, int(max_no_code_retries))
        self.no_images = bool(no_images)
        self.output_dir = Path(output_dir) if output_dir is not None else None
        self.dashboard_events: DashboardEventSink = (
            dashboard_events or NullDashboardEventSink()
        )
        self.include_pixel_source = bool(include_pixel_source)

    def solve(
        self,
        *,
        system_prompt: str,
        user_message: str,
        toolkit: Toolkit,
        max_turns: int = DEFAULT_MAX_CELLS,
        input_queue: queue.Queue[str | None] | None = None,
        dashboard_interaction: DashboardInteractionPort | None = None,
        cancellation: PlannerCancellation | None = None,
    ) -> PlannerResult:
        if not isinstance(toolkit, StatelessCodePolicyTools):
            raise TypeError(
                "StatelessCodeLoop requires a StatelessCodePolicyTools toolkit, "
                f"got {type(toolkit).__name__}"
            )
        effective_cancellation = (
            cancellation if cancellation is not None else PlannerCancellation()
        )
        return run_planner_loop(
            self._solve(
                prompt=user_message,
                policy_tools=toolkit,
                max_turns=max_turns,
                system_prompt=system_prompt,
                input_queue=input_queue,
                dashboard_interaction=dashboard_interaction,
                cancellation=effective_cancellation,
            ),
            cancellation=effective_cancellation,
        )

    @staticmethod
    def _stop_turn(
        state: _SolveState,
        *,
        reason: str,
        detail: str | None = None,
        error_msg: str | None = None,
        clear_error: bool = False,
        allow_new_session: bool | None = None,
        execution_certain: bool | None = None,
        process_interrupted: bool = False,
        turn_started: float | None = None,
        elapsed_s: float | None = None,
        request_text: str | None = None,
        extra: dict[str, Any] | None = None,
        save: bool = True,
    ) -> None:
        state.stop_reason = reason
        state.stop_detail = detail
        if clear_error:
            state.error_msg = None
        elif error_msg is not None:
            state.error_msg = error_msg
        if allow_new_session is not None:
            state.allow_new_session = allow_new_session
        if execution_certain is not None:
            state.execution_certain = execution_certain
        if process_interrupted:
            state.process_interrupted = True
        if save:
            payload: dict[str, Any] = {
                "turn": state.turn,
                "status": state.stop_reason,
            }
            if error_msg is not None:
                payload["error"] = error_msg
            elif detail is not None:
                payload["detail"] = detail
            if request_text is not None:
                payload["request_text"] = request_text
            if extra:
                payload.update(extra)
            if elapsed_s is not None:
                payload["elapsed_s"] = elapsed_s
            elif turn_started is not None:
                payload["elapsed_s"] = round(time.monotonic() - turn_started, 4)
            state.artifacts.save_turn(state.turn, payload)
        state.done = True

    @staticmethod
    def _apply_finish(
        state: _SolveState,
        finish_result: Mapping[str, Any],
        *,
        default_reason: str = "finish",
        override_reason: str | None = None,
        turn_started: float | None = None,
        request_text: str | None = None,
        save: bool = True,
    ) -> None:
        state.finish_result = dict(finish_result)
        if override_reason:
            state.stop_reason = override_reason
        else:
            custom_reason = state.finish_result.get("stop_reason")
            state.stop_reason = (
                str(custom_reason)
                if isinstance(custom_reason, str) and custom_reason
                else default_reason
            )
        state.stop_detail = str(state.finish_result.get("summary") or "") or None
        if save:
            payload: dict[str, Any] = {
                "turn": state.turn,
                "status": state.stop_reason,
                "finish_result": state.finish_result,
            }
            if request_text is not None:
                payload["request_text"] = request_text
            if turn_started is not None:
                payload["elapsed_s"] = round(time.monotonic() - turn_started, 4)
            state.artifacts.save_turn(state.turn, payload)
        state.done = True

    def _emit_usage(self, state: _SolveState) -> None:
        self.dashboard_events.emit(
            UsageEvent(
                inp=state.totals.input_tokens,
                out=state.totals.output_tokens,
                tool_calls=state.history.cell_count,
            )
        )

    def _prepare_solve(
        self,
        *,
        policy_tools: StatelessCodePolicyTools,
        system_prompt: str,
    ) -> _SolveState:
        self.backend.validate_policy_tools(policy_tools)
        effective_system_prompt = self.backend.adapt_system_prompt(system_prompt)

        artifacts = StatelessArtifacts(self.output_dir)
        if effective_system_prompt:
            artifacts.save_system_prompt(effective_system_prompt)

        env_state = getattr(policy_tools, "state", None)
        self.backend.attach_capture(env_state, f"stateless-{uuid.uuid4().hex[:12]}")

        stop_event = threading.Event()
        budget = RetryBudget(
            wall_timeout_s=self.planner_timeout_s,
            turn_timeout_s=self.turn_timeout_s,
            max_retries=self.max_turn_retries,
            stop_event=stop_event,
        )
        collector = ObservationCollector(
            policy_tools,
            no_images=self.no_images,
            include_pixel_source=self.include_pixel_source,
        )
        return _SolveState(
            started=time.monotonic(),
            stop_event=stop_event,
            totals=_RunTotals(),
            history=HistoryStore(),
            retry_stats=RetryStats(),
            artifacts=artifacts,
            budget=budget,
            collector=collector,
            effective_system_prompt=effective_system_prompt,
        )

    async def _collect_observation(
        self, state: _SolveState, turn_started: float
    ) -> ObservationSnapshot | None:
        remaining = state.budget.remaining_wall_s()
        if remaining is not None:
            if remaining <= 0:
                self._stop_turn(
                    state,
                    reason="wall_budget_exhausted",
                    detail="wall timeout exhausted before observation",
                    turn_started=turn_started,
                )
                return None
            try:
                snapshot: ObservationSnapshot = await asyncio.wait_for(
                    asyncio.to_thread(state.collector.collect),
                    timeout=remaining,
                )
            except (asyncio.TimeoutError, TimeoutError):
                self._stop_turn(
                    state,
                    reason="wall_budget_exhausted",
                    detail="wall timeout exhausted during observation",
                    turn_started=turn_started,
                )
                return None
        else:
            snapshot = await asyncio.to_thread(state.collector.collect)

        if snapshot.cancelled or state.stop_event.is_set():
            self._stop_turn(
                state,
                reason="cancelled",
                detail="cancelled during observation",
                process_interrupted=True,
                allow_new_session=False,
                save=False,
            )
            return None

        if snapshot.native_finish is not None:
            self._apply_finish(
                state,
                snapshot.native_finish,
                override_reason=snapshot.native_stop_reason or "native_task_success",
                turn_started=turn_started,
                save=True,
            )
            return None

        if snapshot.is_error:
            detail = snapshot.error or "observation failed"
            self._stop_turn(
                state,
                reason=(
                    "execution_state_unknown"
                    if snapshot.execution_uncertain
                    else "host_error"
                ),
                detail=detail,
                error_msg=detail,
                execution_certain=False if snapshot.execution_uncertain else None,
                allow_new_session=False,
                turn_started=turn_started,
            )
            return None

        if snapshot.images:
            state.artifacts.save_input_images(state.turn, snapshot.images)
        return snapshot

    async def _run_submission_turn(
        self,
        state: _SolveState,
        policy_tools: StatelessCodePolicyTools,
        prompt: str,
        snapshot: ObservationSnapshot,
        max_turns: int,
        turn_started: float,
    ) -> tuple[BackendTurnResult | None, str]:
        try:
            static_prefix, dynamic_suffix = render_history_first_prompt_parts(
                task_prompt=prompt,
                history=state.history,
                observation=snapshot,
                turn=state.turn,
                max_turns=max_turns,
                namespace_epoch=policy_tools.namespace_epoch,
                execution_limits=policy_tools.execution_limits,
                context_window=self.context_window,
                system_prompt=state.effective_system_prompt,
                extra_instruction=state.extra_instruction,
            )
        except InputTokenBudgetExceeded as exc:
            self._stop_turn(
                state,
                reason="token_window_exceeded",
                detail=str(exc),
                clear_error=True,
                turn_started=turn_started,
            )
            return None, ""

        request_text = static_prefix + dynamic_suffix
        next_cell_index = state.history.cell_count + 1
        operator_kwargs: dict[str, Any] = {}
        if self.backend.supports_operator_tools and policy_tools.operator_tool_names():
            operator_kwargs = {
                "operator_tools": policy_tools.operator_tools(),
                "execute_operator_tool": policy_tools.execute_operator_tool,
            }

        async def _call_backend(attempt_timeout_s: float | None) -> BackendTurnResult:
            res = await self.backend.submit_turn(
                turn=state.turn,
                next_cell_index=next_cell_index,
                system_prompt=state.effective_system_prompt,
                static_user_text=static_prefix,
                dynamic_user_text=dynamic_suffix,
                images=snapshot.images,
                timeout_s=attempt_timeout_s,
                **operator_kwargs,
            )
            state.totals.accumulate(res)
            self._emit_usage(state)
            if res.status == "error" and res.retryable:
                raise _RetryableBackendError(res)
            return res

        try:
            turn_result = await run_with_transient_retries(
                _call_backend,
                budget=state.budget,
                stats=state.retry_stats,
                turn=state.turn,
                is_retryable=lambda exc: isinstance(exc, _RetryableBackendError),
                is_capacity_error=lambda exc: (
                    isinstance(exc, _RetryableBackendError) and exc.result.is_capacity
                ),
                enforce_outer_timeout=False,
                has_executed_cells=lambda: state.history.cell_count > 0,
            )
        except WallBudgetExhaustedError as exc:
            self._stop_turn(
                state,
                reason=(
                    "retry_wall_budget_exhausted"
                    if exc.retry_blocked
                    else "wall_budget_exhausted"
                ),
                detail=str(exc),
                allow_new_session=False if exc.retry_blocked else None,
                request_text=request_text,
                turn_started=turn_started,
            )
            return None, request_text
        except InputTokenBudgetExceeded as exc:
            if exc.partial_result is not None:
                state.totals.accumulate(exc.partial_result)
                self._emit_usage(state)
                for op_call in exc.partial_result.operator_tool_calls:
                    state.history.append_operator_tool_call(op_call)
            self._stop_turn(
                state,
                reason="token_window_exceeded",
                detail=str(exc),
                clear_error=True,
                request_text=request_text,
                turn_started=turn_started,
            )
            return None, request_text
        except _RetryableBackendError as exc:
            if state.stop_event.is_set():
                self._stop_turn(
                    state,
                    reason="cancelled",
                    detail="cancelled",
                    process_interrupted=True,
                    allow_new_session=False,
                    save=False,
                )
                return None, request_text
            turn_result = exc.result
        except asyncio.CancelledError:
            self._stop_turn(
                state,
                reason="cancelled",
                detail="cancelled",
                process_interrupted=True,
                allow_new_session=False,
                save=False,
            )
            return None, request_text
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            self._stop_turn(
                state,
                reason="planner_error",
                detail=detail,
                error_msg=detail,
                allow_new_session=False,
                request_text=request_text,
                turn_started=turn_started,
            )
            return None, request_text

        for op_call in turn_result.operator_tool_calls:
            state.history.append_operator_tool_call(op_call)

        if turn_result.assistant_text:
            self.dashboard_events.emit(
                TranscriptEvent({"type": "text", "text": turn_result.assistant_text})
            )

        if turn_result.metadata.get("cleanup_incomplete"):
            state.cleanup_complete = False

        if turn_result.status == "cancelled":
            self._stop_turn(
                state,
                reason="cancelled",
                detail=turn_result.error or "cancelled",
                process_interrupted=True,
                allow_new_session=False,
                save=False,
            )
            return None, request_text

        if turn_result.status == "token_window_exceeded":
            self._stop_turn(
                state,
                reason="token_window_exceeded",
                detail=turn_result.error or "token_window_exceeded",
                clear_error=True,
                request_text=request_text,
                turn_started=turn_started,
            )
            return None, request_text

        if policy_tools.finish_result is not None:
            self._apply_finish(
                state,
                policy_tools.finish_result,
                turn_started=turn_started,
                request_text=request_text,
                save=True,
            )
            return None, request_text

        if turn_result.status == "no_code":
            if turn_result.assistant_text:
                state.history.append_note(state.turn, turn_result.assistant_text)
                state.totals.messages.append(
                    {
                        "role": "assistant",
                        "turn": state.turn,
                        "text": turn_result.assistant_text,
                    }
                )
            state.no_code_retries += 1
            state.artifacts.save_turn(
                state.turn,
                {
                    "turn": state.turn,
                    "status": "no_code",
                    "no_code_retry": state.no_code_retries,
                    "assistant_text": turn_result.assistant_text,
                    "request_text": request_text,
                    "elapsed_s": round(time.monotonic() - turn_started, 4),
                },
            )
            if state.no_code_retries > self.max_no_code_retries:
                self._stop_turn(
                    state,
                    reason="no_code_budget",
                    detail=(
                        f"model produced no python cell after "
                        f"{self.max_no_code_retries} retries"
                    ),
                    clear_error=True,
                    save=False,
                )
                return None, request_text
            state.extra_instruction = _NO_CODE_RETRY_INSTRUCTION
            return None, request_text

        if turn_result.status != "completed" or not turn_result.code:
            detail = (
                turn_result.error or f"backend returned status={turn_result.status!r}"
            )
            self._stop_turn(
                state,
                reason=(
                    "model_returned_without_code"
                    if turn_result.status == "invalid_submission"
                    else "planner_error"
                ),
                detail=detail,
                error_msg=detail,
                allow_new_session=False,
                request_text=request_text,
                turn_started=turn_started,
                extra={"submission_attempts": list(turn_result.submission_attempts)},
            )
            return None, request_text

        return turn_result, request_text

    async def _execute_accepted_cell(
        self,
        state: _SolveState,
        policy_tools: StatelessCodePolicyTools,
        turn_result: BackendTurnResult,
        request_text: str,
        turn_started: float,
    ) -> None:
        assert turn_result.code is not None
        state.no_code_retries = 0
        state.extra_instruction = None
        policy_tools.begin_turn(state.turn)

        self.dashboard_events.emit(
            TranscriptEvent(
                {
                    "type": "tool_call",
                    "tool": PYTHON_TOOL_NAME,
                    "args": {"code": turn_result.code},
                }
            )
        )

        tool_result: Any = None
        cell_error: str | None = None
        try:
            tool_result = await _execute_python_cell_safely(
                policy_tools,
                turn_result.code,
                tool_capture=turn_result.accepted_tool_capture,
            )
        except asyncio.CancelledError:
            self._stop_turn(
                state,
                reason="cancelled",
                detail="cancelled during cell execution",
                process_interrupted=True,
                allow_new_session=False,
                execution_certain=False if policy_tools.execution_uncertain else None,
                save=False,
            )
            if policy_tools.worker_unreaped:
                state.cleanup_complete = False
            return
        except Exception as exc:
            logger.warning("Python cell execution raised: %s", exc)
            cell_error = f"{type(exc).__name__}: {exc}"

        record = policy_tools.last_cell_record
        if record is not None:
            if turn_result.assistant_text and not record.assistant_note:
                record.assistant_note = turn_result.assistant_text
            state.history.append_cell(record)
            state.totals.messages.append(
                {
                    "role": "cell",
                    "turn": state.turn,
                    "cell_id": f"cell_{record.cell_id:06d}",
                    "code": record.code,
                    "stop_reason": record.stop_reason,
                    "error": record.error,
                    "finished": record.finished,
                }
            )

        tool_error_code: str | None = None
        tool_error_detail: str | None = None
        if (
            record is None
            and cell_error is None
            and isinstance(tool_result, ToolResult)
            and (
                tool_result.is_error
                or (
                    isinstance(tool_result.data, dict)
                    and ("error" in tool_result.data or "code" in tool_result.data)
                )
            )
        ):
            data = tool_result.data if isinstance(tool_result.data, dict) else {}
            raw_error = data.get("error")
            raw_code = data.get("code")
            if raw_code is None and isinstance(raw_error, dict):
                raw_code = raw_error.get("code")
            tool_error_code = str(raw_code) if raw_code is not None else None
            tool_error_detail = str(
                raw_error
                if raw_error is not None
                else f"python tool returned error (code={tool_error_code!r})"
            )
            if tool_error_code not in {"tool_limit", "tool_cancelled"}:
                cell_error = tool_error_detail

        self.dashboard_events.emit(
            TranscriptEvent(
                {
                    "type": "tool_result",
                    "tool": PYTHON_TOOL_NAME,
                    "result": _summarize_cell_tool_result(
                        record, fallback_error=cell_error or tool_error_detail
                    ),
                }
            )
        )
        self._emit_usage(state)

        cell_artifact_fields = {
            "cell_id": f"cell_{record.cell_id:06d}" if record is not None else None,
            "code": turn_result.code,
            "tool_call_id": turn_result.tool_call_id,
            "assistant_text": turn_result.assistant_text,
            "submission_attempts": list(turn_result.submission_attempts),
            "request_text": request_text,
            "backend_elapsed_s": turn_result.elapsed_s,
        }

        if tool_error_code == "tool_limit":
            self._stop_turn(
                state,
                reason="tool_limit",
                detail=tool_error_detail,
                turn_started=turn_started,
                extra=cell_artifact_fields,
            )
            return

        if tool_error_code == "tool_cancelled":
            self._stop_turn(
                state,
                reason="cancelled",
                detail=tool_error_detail or "cancelled during cell execution",
                process_interrupted=True,
                allow_new_session=False,
                execution_certain=False if policy_tools.execution_uncertain else None,
                save=False,
            )
            return

        if cell_error is not None:
            self._stop_turn(
                state,
                reason=(
                    "execution_state_unknown"
                    if policy_tools.execution_uncertain
                    else "planner_error"
                ),
                detail=cell_error,
                error_msg=cell_error,
                execution_certain=False if policy_tools.execution_uncertain else None,
                allow_new_session=False,
                turn_started=turn_started,
                extra=cell_artifact_fields,
            )
            return

        state.artifacts.save_turn(
            state.turn,
            {
                "turn": state.turn,
                "status": "completed",
                **cell_artifact_fields,
                "elapsed_s": round(time.monotonic() - turn_started, 4),
            },
        )

        if policy_tools.finish_result is not None:
            self._apply_finish(state, policy_tools.finish_result, save=False)
            return

        if policy_tools.execution_uncertain:
            detail = (
                record.error if record is not None and record.error else None
            ) or "robot execution state became uncertain"
            self._stop_turn(
                state,
                reason="execution_state_unknown",
                detail=detail,
                error_msg=detail,
                execution_certain=False,
                allow_new_session=False,
                save=False,
            )

    def _finalize_result(
        self, state: _SolveState, policy_tools: StatelessCodePolicyTools
    ) -> PlannerResult:
        if policy_tools.execution_uncertain:
            state.execution_certain = False
        if not state.cleanup_complete:
            state.allow_new_session = False

        default_category = (
            "finish"
            if state.finish_result is not None and state.error_msg is None
            else "error"
        )
        stop_info = build_stop_info(
            reason=state.stop_reason,
            category=STOP_REASON_CATEGORIES.get(state.stop_reason, default_category),
            detail=state.stop_detail,
            execution_certain=state.execution_certain,
            cleanup_complete=state.cleanup_complete,
            allow_new_session=state.allow_new_session,
            process_interrupted=state.process_interrupted,
        )
        elapsed_s = round(time.monotonic() - state.started, 4)
        stats: dict[str, Any] = {
            "backend": self.backend.transport_name,
            "model": self.backend.model_name,
            "turns": state.totals.turns,
            "turns_used": state.history.cell_count,
            "cells_executed": state.history.cell_count,
            "tool_calls": state.history.cell_count,
            "act_calls": state.history.total_act_calls,
            "requests": state.totals.requests,
            "input_tokens": state.totals.input_tokens,
            "total_input_tokens": state.totals.input_tokens,
            "cached_input_tokens": state.totals.cached_input_tokens,
            "output_tokens": state.totals.output_tokens,
            "total_output_tokens": state.totals.output_tokens,
            "reasoning_output_tokens": state.totals.reasoning_output_tokens,
            "usage_observed": state.totals.usage_observed,
            "retries_used": state.retry_stats.retries_used,
            "capacity_fast_retries": state.retry_stats.capacity_fast_retries,
            "elapsed_s": elapsed_s,
            "namespace_epoch": policy_tools.namespace_epoch,
        }
        state.artifacts.save_report(
            {
                "backend": self.backend.transport_name,
                "model": self.backend.model_name,
                "stop_reason": state.stop_reason,
                "stop_info": stop_info,
                "finish_result": state.finish_result,
                "error": state.error_msg,
                "stats": stats,
                "retry_attempts": state.retry_stats.attempts,
            }
        )
        return PlannerResult(
            finish_result=state.finish_result,
            messages=state.totals.messages,
            stats=stats,
            error=state.error_msg,
            stop_reason=state.stop_reason,
            stop_info=stop_info,
        )

    async def _solve(
        self,
        *,
        prompt: str,
        policy_tools: StatelessCodePolicyTools,
        max_turns: int,
        system_prompt: str,
        input_queue: queue.Queue[str | None] | None,
        dashboard_interaction: DashboardInteractionPort | None,
        cancellation: PlannerCancellation,
    ) -> PlannerResult:
        state = self._prepare_solve(
            policy_tools=policy_tools, system_prompt=system_prompt
        )

        def _cancel_active_cell_async() -> None:
            with contextlib.suppress(BaseException):
                policy_tools.cancel_active_and_wait()

        def _trigger_cancel() -> None:
            state.stop_event.set()
            self.backend.cancel()

        def _trigger_cancel_all() -> None:
            _trigger_cancel()
            cancellation.cancel()
            threading.Thread(
                target=_cancel_active_cell_async,
                name="stateless-cancel-cell",
                daemon=True,
            ).start()

        watcher_stop: threading.Event | None = None
        watcher_thread: threading.Thread | None = None
        if input_queue is not None:
            watcher_stop, watcher_thread = _start_input_queue_watcher(
                input_queue, stop_event=state.stop_event, on_cancel=_trigger_cancel_all
            )

        dashboard_watcher_stop: threading.Event | None = None
        dashboard_watcher_thread: threading.Thread | None = None
        if dashboard_interaction is not None:
            if getattr(dashboard_interaction, "planner_activity", None) != "ended":
                with contextlib.suppress(Exception):
                    dashboard_interaction.set_planner_activity(
                        "busy", accepting_input=False
                    )
            dashboard_watcher_stop, dashboard_watcher_thread = (
                _start_dashboard_interaction_watcher(
                    dashboard_interaction,
                    stop_event=state.stop_event,
                    on_cancel=_trigger_cancel_all,
                )
            )

        cancel_cm = cancellation.bind(_trigger_cancel)
        try:
            cancel_cm.__enter__()
            policy_tools.set_tool_budget(max_turns)
            while not state.done:
                if state.stop_event.is_set():
                    self._stop_turn(
                        state,
                        reason="cancelled",
                        detail="cancelled",
                        process_interrupted=True,
                        allow_new_session=False,
                        save=False,
                    )
                    break

                if state.history.cell_count >= max_turns:
                    self._stop_turn(
                        state,
                        reason="tool_limit",
                        detail=f"reached max_turns={max_turns} Python cells",
                        save=False,
                    )
                    break

                state.turn += 1
                state.totals.turns = state.turn
                turn_started = time.monotonic()

                _, wall_detail = state.budget.compute_attempt_timeout_s(
                    turn=state.turn, attempt_index=1
                )
                if wall_detail is not None:
                    self._stop_turn(
                        state,
                        reason="wall_budget_exhausted",
                        detail=wall_detail,
                        elapsed_s=0.0,
                    )
                    break

                if (
                    not state.stop_event.is_set()
                    and not cancellation.requested
                    and hasattr(policy_tools, "resume_calls")
                ):
                    remaining = state.budget.remaining_wall_s()
                    if remaining is not None and remaining <= 0:
                        self._stop_turn(
                            state,
                            reason="wall_budget_exhausted",
                            detail="wall timeout exhausted before resuming calls",
                            turn_started=turn_started,
                        )
                        break
                    resume_timeout_s = 5.0 if remaining is None else remaining
                    resumed = await asyncio.to_thread(
                        _call_resume_calls, policy_tools, resume_timeout_s
                    )
                    if not resumed:
                        state.cleanup_complete = False
                        self._stop_turn(
                            state,
                            reason="wall_budget_exhausted",
                            detail="timed out waiting to resume toolkit calls",
                            turn_started=turn_started,
                        )
                        break

                snapshot = await self._collect_observation(state, turn_started)
                if snapshot is None:
                    break

                turn_result, request_text = await self._run_submission_turn(
                    state, policy_tools, prompt, snapshot, max_turns, turn_started
                )
                if turn_result is None:
                    if state.done:
                        break
                    continue

                await self._execute_accepted_cell(
                    state, policy_tools, turn_result, request_text, turn_started
                )
        except asyncio.CancelledError:
            self._stop_turn(
                state,
                reason="cancelled",
                detail="cancelled",
                process_interrupted=True,
                allow_new_session=False,
                save=False,
            )
        finally:
            cancel_cm.__exit__(None, None, None)
            if watcher_stop is not None:
                watcher_stop.set()
            if watcher_thread is not None:
                watcher_thread.join(timeout=0.2)
            if dashboard_watcher_stop is not None:
                dashboard_watcher_stop.set()
            if dashboard_watcher_thread is not None:
                dashboard_watcher_thread.join(timeout=0.2)

            # 1. Always drain active python cell BEFORE closing backend/MCP.
            try:
                drained = await cancel_and_wait(policy_tools.cancel_active_and_wait)
                if not drained:
                    state.cleanup_complete = False
                    policy_tools.mark_worker_unreaped()
            except BaseException:
                state.cleanup_complete = False
                policy_tools.mark_worker_unreaped()

            with contextlib.suppress(Exception):
                policy_tools.set_tool_budget(None)

            # 2. Close backend (SDK / HttpMcpServer / temp dirs).
            try:
                await self.backend.aclose()
            except BaseException as exc:
                logger.warning("Stateless backend aclose() failed: %s", exc)
                state.cleanup_complete = False

            if dashboard_interaction is not None:
                with contextlib.suppress(Exception):
                    if getattr(
                        dashboard_interaction, "task_replacement_requested", False
                    ):
                        dashboard_interaction.complete_task_replacement()
                    else:
                        dashboard_interaction.seal_interaction()

        return self._finalize_result(state, policy_tools)


def build_stateless_planner(
    planner_type: str,
    *,
    output_dir: str | Path | None = None,
    base_url: str | None = None,
    model: str | None = None,
    api_model: Any | None = None,
    max_tokens: int = 8192,
    context_window: int | None = None,
    planner_timeout_s: float | None = None,
    turn_timeout_s: float | None = None,
    reasoning_effort: str = "high",
    codex_sandbox: str = "read-only",
    dashboard_events: DashboardEventSink | None = None,
    no_images: bool = False,
    model_overrides: ModelRequestOverrides | None = None,
    cwd: str | Path | None = None,
) -> StatelessCodeLoop:
    """Assemble ``StatelessCodeLoop`` with the requested async transport backend."""
    effective_timeout_s = (
        DEFAULT_TURN_TIMEOUT_S if turn_timeout_s is None else float(turn_timeout_s)
    )

    if planner_type == "api":
        from pydantic_ai_harness.compaction import resolve_context_window

        from rpent.planner.stateless.backends.api import ApiStatelessBackend

        resolved_model = api_model
        if resolved_model is None:
            from rpent.planner import base as planner_base

            resolved_model = planner_base.build_api_model(model, base_url)
        effective_ctx = context_window
        if effective_ctx is None:
            resolved_ctx: int | None = None
            try:
                resolved_ctx = resolve_context_window(resolved_model)
            except Exception:
                model_id = getattr(resolved_model, "model_name", None)
                if isinstance(model_id, str) and model_id:
                    try:
                        resolved_ctx = resolve_context_window(model_id)
                    except Exception:
                        resolved_ctx = None
            if isinstance(resolved_ctx, int) and resolved_ctx > 0:
                effective_ctx = resolved_ctx
            else:
                effective_ctx = DEFAULT_MAX_INPUT_TOKENS
        backend: StatelessBackend = ApiStatelessBackend(
            model=resolved_model,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            model_overrides=model_overrides,
            max_input_tokens=effective_ctx,
            no_images=no_images,
            timeout_s=effective_timeout_s,
        )
    elif planner_type == "codex":
        if model_overrides is not None:
            raise ValueError("model_overrides is only supported for the 'api' planner")
        from rpent.planner.stateless.backends.codex import CodexStatelessBackend

        effective_ctx = (
            DEFAULT_MAX_INPUT_TOKENS if context_window is None else context_window
        )
        backend = CodexStatelessBackend(
            model=model,
            reasoning_effort=reasoning_effort,
            base_url=base_url,
            timeout_s=effective_timeout_s,
            sandbox=codex_sandbox,
            no_images=no_images,
            cwd=cwd,
        )
    else:
        raise ValueError(
            f"--policy-mode stateless is only supported for api and codex planners, "
            f"got {planner_type!r}"
        )

    return StatelessCodeLoop(
        backend,
        context_window=effective_ctx,
        planner_timeout_s=planner_timeout_s,
        turn_timeout_s=effective_timeout_s,
        no_images=no_images,
        output_dir=output_dir,
        dashboard_events=dashboard_events,
    )
