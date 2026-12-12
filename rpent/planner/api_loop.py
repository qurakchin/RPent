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

"""API planner composed from Pydantic AI and Harness capabilities.

The SDK owns model requests, tool scheduling, retries, queued-message delivery,
and cancellation. Harness owns compaction; clai owns terminal interaction.
RPent's runner saves the returned transcript through its existing output flow.
"""

import asyncio
import json
import math
import re
import threading
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

from jsonschema import Draft202012Validator
from pydantic_ai import (
    Agent,
    BinaryContent,
    CallToolsNode,
    CancellationToken,
    EnqueuedMessagesEvent,
    FunctionToolset,
    ModelRequestNode,
    ModelRetry,
    ModelSettings,
    PartEndEvent,
    RunCancelled,
    RunContext,
    RunUsage,
    StructuredDict,
    TextPart,
    ThinkingPart,
    Tool,
    ToolCallPart,
    ToolOutput,
    ToolReturn,
    UsageLimits,
)
from pydantic_ai.agent import WrapperAgent
from pydantic_ai.capabilities import AbstractCapability, Thinking, on_event
from pydantic_ai.capabilities.abstract import AgentNode, NodeResult, WrapRunHandler
from pydantic_ai.exceptions import (
    FallbackExceptionGroup,
    ModelAPIError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
    UserError,
)
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    SystemPromptPart,
    UserContent,
    UserPromptPart,
)
from pydantic_ai.models import (
    Model,
    ModelRequestContext,
    ModelRequestParameters,
    StreamedResponse,
)
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.result import FinalResult
from pydantic_ai.run import AgentRun, AgentRunResult
from pydantic_ai_harness.compaction import (
    DEFAULT_CONTEXT_WINDOW,
    ClampOversizedMessages,
    ClearToolResults,
    ContextUsageEvent,
    DeduplicateFileReads,
    FallbackCompaction,
    ReportContextUsage,
    SlidingWindowCompaction,
    SummarizingCompaction,
    TieredCompaction,
    drain_summary_events,
    resolve_context_window,
)
from pydantic_graph import End

from rpent.dashboard.events import DashboardEventSink, TranscriptEvent, UsageEvent
from rpent.dashboard.interaction import DashboardInteractionPort, DashboardMessage
from rpent.dashboard.planner_control import PlannerInteractionControl
from rpent.planner.base import (
    REASONING_EFFORTS,
    Planner,
    PlannerCancellation,
    PlannerResult,
    _wait_for_cleanup,
    cancel_and_wait,
    execute_tool,
    run_planner_loop,
)
from rpent.planner.model_settings import (
    ModelRequestOverrides,
    build_model_settings,
    should_omit_reasoning_effort,
    validate_reasoning_overrides,
)
from rpent.planner.stateless.artifacts import StatelessArtifacts, build_stop_info
from rpent.planner.stateless.compaction import (
    StatelessCompaction,
    format_wall_budget_detail,
)
from rpent.planner.stateless.history import DEFAULT_MAX_INPUT_TOKENS
from rpent.planner.stateless.observation import ObservationCollector
from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools
from rpent.planner.stateless.retry import (
    DEFAULT_RETRY_BACKOFFS_S,
    DEFAULT_TURN_TIMEOUT_S,
    RetryBudget,
    RetryStats,
    WallBudgetExhaustedError,
)
from rpent.prompt.api import (
    API_COMPACTION_SUMMARY_PROMPT,
    API_PLANNER_INSTRUCTIONS,
    render_environment_context,
)
from rpent.session.env_capture import current_tool_call
from rpent.session.planner_capture import CapturingModel, sdk_payload
from rpent.tools.base import finish_payload
from rpent.tools.toolkit import Toolkit, ToolLimitExceeded, ToolResult
from rpent.utils.logging import get_logger
from rpent.utils.templates import substitute

logger = get_logger("api")


def _is_response_truncation(exc: UnexpectedModelBehavior) -> bool:
    """Match the SDK's token-limit-without-usable-output failure."""
    message = str(exc).lower()
    return "token limit" in message and "before any response was generated" in message


class ApiAgentLoop(Planner):
    """Implement ``Planner`` with a native Agent and reusable Harness capabilities."""

    def __init__(
        self,
        *,
        model: Model,
        dashboard_events: DashboardEventSink,
        max_tokens: int = 8192,
        context_window: int | None = None,
        reasoning_effort: str = "none",
        no_images: bool = False,
        timeout_s: float | None = 1200,
        interactive: bool = False,
        stateless: bool = False,
        model_overrides: ModelRequestOverrides | None = None,
        turn_timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
        retry_backoffs_s: tuple[float, ...] | None = None,
    ) -> None:
        if reasoning_effort not in REASONING_EFFORTS:
            raise ValueError(f"unsupported reasoning effort: {reasoning_effort}")
        validate_reasoning_overrides(reasoning_effort, model_overrides)
        if max_tokens < 1 or not math.isfinite(turn_timeout_s) or turn_timeout_s <= 0:
            raise ValueError("max_tokens and turn_timeout_s must be positive")
        if timeout_s is not None and (not math.isfinite(timeout_s) or timeout_s <= 0):
            raise ValueError("timeout_s must be positive and finite")
        if context_window is not None and context_window < 1:
            raise ValueError("context_window must be positive")
        if retry_backoffs_s is not None and any(
            isinstance(b, bool)
            or not isinstance(b, (int, float))
            or not math.isfinite(b)
            or b < 0
            for b in retry_backoffs_s
        ):
            raise ValueError("retry_backoffs_s values must be finite and non-negative")
        if (
            not stateless
            and model_overrides is not None
            and model_overrides.tool_choice is not None
        ):
            raise ValueError(
                "model_overrides.tool_choice is only supported in stateless mode"
            )
        self.model = model
        self.dashboard_events = dashboard_events
        self.max_tokens = max_tokens
        self.context_window = context_window
        self.reasoning_effort = reasoning_effort
        self.no_images = no_images
        self.timeout_s = timeout_s
        self.interactive = interactive
        self.stateless = stateless
        self.model_overrides = model_overrides
        self.turn_timeout_s = turn_timeout_s
        self.retry_backoffs_s = (
            tuple(retry_backoffs_s)
            if retry_backoffs_s is not None
            else DEFAULT_RETRY_BACKOFFS_S
        )

    def solve(
        self,
        *,
        system_prompt: str,
        user_message: str,
        toolkit: Toolkit,
        max_turns: int,
        input_queue=None,
        dashboard_interaction: DashboardInteractionPort | None = None,
        cancellation: PlannerCancellation | None = None,
    ) -> PlannerResult:
        """Run a conversation and return its transcript for RPent to save."""
        if max_turns < 1:
            raise ValueError("max_turns must be positive")
        if input_queue is not None:
            raise ValueError("api does not use RPent's terminal input queue")
        if self.interactive and dashboard_interaction is not None:
            raise ValueError("clai and Dashboard cannot run together")
        validate_reasoning_overrides(self.reasoning_effort, self.model_overrides)
        try:
            return run_planner_loop(
                self._solve(
                    system_prompt,
                    user_message,
                    toolkit,
                    max_turns,
                    dashboard_interaction,
                    cancellation=cancellation if self.stateless else None,
                ),
                None if self.stateless else cancellation,
            )
        finally:
            toolkit.set_tool_budget(None)

    async def _solve(
        self,
        system_prompt: str,
        user_message: str,
        toolkit: Toolkit,
        max_turns: int,
        interaction: DashboardInteractionPort | None,
        cancellation: PlannerCancellation | None = None,
    ) -> PlannerResult:
        started = time.monotonic()
        omit_reasoning = should_omit_reasoning_effort(
            self.reasoning_effort, self.model_overrides
        )
        effective_reasoning_effort = None if omit_reasoning else self.reasoning_effort

        stateless_compaction: StatelessCompaction | None = None
        stateless_policy_tools: StatelessCodePolicyTools | None = None
        stateless_artifacts: StatelessArtifacts | None = None
        stateless_output_dir: Path | None = None
        effective_context_window = self.context_window
        if self.stateless:
            if not isinstance(toolkit, StatelessCodePolicyTools):
                raise TypeError(
                    "ApiAgentLoop(stateless=True) requires a "
                    "StatelessCodePolicyTools toolkit"
                )
            if (
                self.model_overrides is not None
                and self.model_overrides.tool_choice == "auto"
            ):
                from rpent.prompt.stateless_code import adapt_stateless_system_prompt

                system_prompt = adapt_stateless_system_prompt(
                    system_prompt,
                    transport="api",
                    python_tool_format=True,
                )
            stateless_policy_tools = toolkit
            effective_context_window = (
                self.context_window
                or resolve_context_window(self.model)
                or DEFAULT_MAX_INPUT_TOKENS
            )
            toolkit_output_dir = getattr(toolkit, "output_dir", None) or getattr(
                toolkit, "_output_dir", None
            )
            if toolkit_output_dir is not None:
                out_path = Path(toolkit_output_dir)
                stateless_output_dir = (
                    out_path.parent if out_path.name == "code_policy" else out_path
                )
        toolkit.set_tool_budget(max_turns)
        conversation_id = uuid4().hex
        try:
            state = toolkit.state
        except RuntimeError:
            state = None
        capture = (
            CapturingModel(self.model, state, conversation_id)
            if state is not None and state.get_task() is not None
            else None
        )
        adapter = _HarnessToolkit(
            toolkit,
            dashboard_events=self.dashboard_events,
            no_images=self.no_images,
            capture=capture,
            include_read_image=not self.stateless,
        )
        retry_stats = RetryStats()
        retry_budget: RetryBudget | None = None
        retrying_model: _StatelessTimeoutModel | None = None
        if self.stateless:
            assert stateless_policy_tools is not None
            stateless_artifacts = StatelessArtifacts(stateless_output_dir)
            stateless_artifacts.save_system_prompt(system_prompt)
            retry_budget = RetryBudget(
                turn_timeout_s=self.turn_timeout_s,
                wall_timeout_s=None if self.interactive else self.timeout_s,
                started=started,
                backoffs_s=self.retry_backoffs_s,
                capacity_backoffs_s=self.retry_backoffs_s,
                stop_event=adapter.stopping,
            )
            retrying_model = _StatelessTimeoutModel(
                capture if capture is not None else self.model,
                budget=retry_budget,
            )
            collector = ObservationCollector(
                toolkit,
                no_images=self.no_images,
                policy_tools=stateless_policy_tools,
                include_pixel_source=True,
            )
            stateless_compaction = StatelessCompaction(
                policy_tools=stateless_policy_tools,
                observation_collector=collector,
                task_prompt=user_message,
                system_prompt=system_prompt,
                context_window=effective_context_window,
                max_turns=max_turns,
                model_overrides=self.model_overrides,
                output_dir=stateless_output_dir,
                retry_budget=retry_budget,
                retry_stats=retry_stats,
                artifacts=stateless_artifacts,
                external_stop_event=adapter.external_stopping,
            )
            retrying_model.set_turn_deadline_getter(
                lambda: stateless_compaction.turn_deadline
            )
        request_limit = max(max_turns * 6 + 10, 20) if self.stateless else None
        session = _Session(
            adapter,
            conversation_id,
            interactive=self.interactive,
            stateless=self.stateless,
            request_limit=request_limit,
            stateless_compaction=stateless_compaction,
        )
        compaction: AbstractCapability = (
            stateless_compaction
            if stateless_compaction is not None
            else _build_compaction(
                self.model,
                max_tokens=self.max_tokens,
                context_window=self.context_window,
            )
        )
        capabilities: list[AbstractCapability] = [
            # Enforce the tool-call budget before compaction can summarize.
            session,
            compaction,
        ]
        if not self.stateless:
            capabilities.append(
                ReportContextUsage(
                    context_window=effective_context_window,
                    tokenizer=_estimate_tokens,
                )
            )
        if not omit_reasoning:
            capabilities.append(
                Thinking(
                    False if self.reasoning_effort == "none" else self.reasoning_effort
                )
            )
        agent_model: Model = (
            retrying_model
            if retrying_model is not None
            else (capture if capture is not None else self.model)
        )
        agent = Agent(
            agent_model,
            name="rpent_api",
            system_prompt=(
                system_prompt
                if self.stateless
                else (API_PLANNER_INSTRUCTIONS, system_prompt)
            ),
            output_type=adapter.output_types,
            toolsets=[adapter],
            # Accepted finish skips sibling tool calls in the same response.
            end_strategy="early",
            # Finish refusals consume tool budget too.
            retries=(
                {"output": max_turns, "tools": max(max_turns * 4, 20)}
                if self.stateless
                else {"output": max_turns}
            ),
            model_settings=_build_model_settings(
                self.model,
                self.max_tokens,
                effective_reasoning_effort,
                parallel_tool_calls=not self.stateless,
                overrides=self.model_overrides,
            ),
            capabilities=capabilities,
        )
        if interaction is not None:
            session.control = PlannerInteractionControl(
                interaction=interaction,
                cancel_active_and_wait=adapter.cancel_active_and_wait,
                resume_calls=toolkit.resume_calls,
                emit_user=session.emit_user,
                emit_initial_user=lambda: session.emit_user(user_message),
                defer_message_ack=True,
                submit_while_busy=not self.stateless,
            )
        run_task: asyncio.Task[Any] | None = None
        loop = asyncio.get_running_loop()

        def _cancel_run_task() -> None:
            adapter.external_stopping.set()
            adapter.stopping.set()
            if run_task is not None:
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(run_task.cancel)

        try:
            if self.stateless and cancellation is not None and cancellation.requested:
                raise asyncio.CancelledError
            run_task = asyncio.create_task(
                session.run(_ConversationAgent(agent), user_message)
            )
            cancel_ctx = (
                cancellation.bind(_cancel_run_task)
                if self.stateless and cancellation is not None
                else nullcontext()
            )
            with cancel_ctx:
                done, _ = await asyncio.wait(
                    (run_task,),
                    timeout=None
                    if (self.interactive or self.stateless)
                    else self.timeout_s,
                )
                if not done:
                    session.stop_reason = "timeout"
                    session.diagnostics.append(
                        f"planner timed out after {self.timeout_s:g}s"
                    )
                    session._closing = True
                    run_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await run_task
                else:
                    await run_task
        except asyncio.CancelledError:
            if not self.stateless:
                raise
            adapter.stopping.set()
            session._closing = True
            session.stop_reason = "cancelled"
            session.stop_info = build_stop_info(
                reason="cancelled",
                category="cancelled",
                process_interrupted=True,
                execution_certain=not bool(
                    getattr(stateless_policy_tools, "execution_uncertain", False)
                ),
            )
        except ToolLimitExceeded as exc:
            if not session.diagnostics:
                session.stop_reason = "tool_limit"
            logger.info("%s", exc)
        except WallBudgetExhaustedError as exc:
            reason = exc.stop_reason
            detail = format_wall_budget_detail(exc)
            execution_certain = not bool(
                getattr(stateless_policy_tools, "execution_uncertain", False)
            )
            session.stop_reason = reason
            if exc.retry_blocked:
                session.stop_info = build_stop_info(
                    reason=reason,
                    category="error",
                    detail=detail,
                    execution_certain=execution_certain,
                    result_delivery_complete=False,
                    allow_new_session=False,
                    error_preceded_cancel=True,
                )
                if detail not in session.diagnostics:
                    session.diagnostics.append(detail)
            else:
                session.stop_info = build_stop_info(
                    reason=reason,
                    category="timeout",
                    detail=detail,
                    execution_certain=execution_certain,
                )
            logger.warning("%s", detail)
        except Exception as exc:
            session.record_failure(exc)
            if session.stop_reason in {"response_truncated", "request_limit"}:
                logger.warning("%s", session.diagnostics[-1])
            else:
                logger.exception("Harness planner failed")
        finally:
            try:
                if run_task is not None and not run_task.done():
                    run_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await _wait_for_cleanup(run_task)
            except Exception as exc:
                session.record_failure(exc, cleanup=True)
            finally:
                if stateless_compaction is not None:
                    stateless_compaction.close()
                session.emit_usage()
        finish_result = (
            adapter.finish_result
            or (
                toolkit.finish_result
                if isinstance(toolkit, StatelessCodePolicyTools)
                else None
            )
            or (
                stateless_compaction.native_finish_result
                if stateless_compaction is not None
                else None
            )
        )
        usage_details = getattr(session.usage, "details", None) or {}
        reasoning_output_tokens = int(
            usage_details.get("reasoning_tokens")
            or (
                retrying_model.reasoning_output_tokens
                if retrying_model is not None
                else 0
            )
        )
        requests_count = max(
            int(getattr(session.usage, "requests", 0) or 0),
            retrying_model.requests if retrying_model is not None else 0,
        )
        execution_uncertain = bool(
            getattr(stateless_policy_tools, "execution_uncertain", False)
        )
        stop_reason = session.stop_reason
        stop_info = session.stop_info
        if stateless_compaction is not None:
            prior_terminal_reason = stateless_compaction.terminal_stop_reason
            prior_terminal_info = stateless_compaction.terminal_stop_info
            prior_terminal_is_error = prior_terminal_reason in {
                "host_error",
                "execution_state_unknown",
            } or (
                isinstance(prior_terminal_info, dict)
                and prior_terminal_info.get("category") == "error"
            )
            if (
                stop_reason == "cancelled"
                and prior_terminal_reason is not None
                and prior_terminal_is_error
            ):
                stop_reason = prior_terminal_reason
                base_info = prior_terminal_info or {}
                stop_info = build_stop_info(
                    reason=str(base_info.get("reason") or stop_reason),
                    category=base_info.get("category") or "error",
                    detail=base_info.get("detail")
                    or ("; ".join(session.diagnostics) or None),
                    execution_certain=(
                        bool(base_info.get("execution_certain", True))
                        and not execution_uncertain
                    ),
                    result_delivery_complete=base_info.get("result_delivery_complete"),
                    cleanup_complete=(
                        bool(base_info.get("cleanup_complete", True))
                        and session.cleanup_complete
                    ),
                    allow_new_session=False,
                    process_interrupted=bool(
                        base_info.get("process_interrupted", False)
                    ),
                    error_preceded_cancel=True,
                )
                if (
                    stop_info.get("detail")
                    and str(stop_info["detail"]) not in session.diagnostics
                ):
                    session.diagnostics.append(str(stop_info["detail"]))
            elif (
                stop_reason
                not in {
                    "planner_error",
                    "response_truncated",
                    "request_limit",
                    "timeout",
                    "cancelled",
                }
                or (
                    stop_reason == "planner_error"
                    and prior_terminal_reason == "model_returned_without_code"
                )
            ) and prior_terminal_reason is not None:
                stop_reason = prior_terminal_reason
                stop_info = prior_terminal_info or build_stop_info(
                    reason=stop_reason,
                    execution_certain=not execution_uncertain,
                )
                if (
                    (
                        stop_info.get("category") == "error"
                        or stop_reason
                        in {
                            "retry_wall_budget_exhausted",
                            "host_error",
                            "execution_state_unknown",
                        }
                    )
                    and stop_info.get("detail")
                    and not session.diagnostics
                ):
                    session.diagnostics.append(str(stop_info["detail"]))
            elif stop_info is None:
                stop_info = build_stop_info(
                    reason=stop_reason,
                    detail="; ".join(session.diagnostics) or None,
                    execution_certain=not execution_uncertain,
                    cleanup_complete=session.cleanup_complete,
                    process_interrupted=(stop_reason == "cancelled"),
                )
            else:
                stop_info = build_stop_info(
                    reason=str(stop_info.get("reason") or stop_reason),
                    category=stop_info.get("category"),
                    detail=stop_info.get("detail")
                    or ("; ".join(session.diagnostics) or None),
                    execution_certain=(
                        bool(stop_info.get("execution_certain", True))
                        and not execution_uncertain
                    ),
                    result_delivery_complete=stop_info.get("result_delivery_complete"),
                    cleanup_complete=(
                        bool(stop_info.get("cleanup_complete", True))
                        and session.cleanup_complete
                    ),
                    allow_new_session=(
                        False
                        if execution_uncertain
                        else stop_info.get("allow_new_session")
                    ),
                    process_interrupted=bool(
                        stop_info.get("process_interrupted", stop_reason == "cancelled")
                    ),
                    error_preceded_cancel=bool(
                        stop_info.get("error_preceded_cancel", False)
                    ),
                )
            if stop_info is not None and execution_uncertain:
                stop_info = dict(stop_info)
                stop_info["execution_certain"] = False
                stop_info["allow_new_session"] = False
            if stop_info is not None and not session.cleanup_complete:
                stop_info = dict(stop_info)
                stop_info["cleanup_complete"] = False
                stop_info["execution_certain"] = False
                stop_info["allow_new_session"] = False
                mark_unreaped = getattr(
                    stateless_policy_tools, "mark_worker_unreaped", None
                )
                if callable(mark_unreaped):
                    mark_unreaped()
            if stop_reason in {"cancelled", "execution_state_unknown", "host_error"}:
                finish_result = None
        elif not session.cleanup_complete:
            if stop_info is None:
                stop_info = build_stop_info(
                    reason=stop_reason,
                    detail="; ".join(session.diagnostics) or None,
                    cleanup_complete=False,
                    allow_new_session=False,
                    process_interrupted=(stop_reason == "cancelled"),
                )
            else:
                stop_info = dict(stop_info)
                stop_info["cleanup_complete"] = False
                stop_info["allow_new_session"] = False

        error_text = (
            None
            if stop_reason
            in {"model_output", "token_window_exceeded", "wall_budget_exhausted"}
            else ("; ".join(session.diagnostics) or None)
        )
        if stateless_compaction is not None:
            history_records = stateless_compaction.history.records
            stats: dict[str, Any] = {
                "total_input_tokens": session.usage.input_tokens,
                "total_output_tokens": session.usage.output_tokens,
                "total_cached_input_tokens": session.usage.cache_read_tokens,
                "turns_used": stateless_compaction.turn,
                "cells_executed": len(history_records),
                "tool_calls": sum(len(r.calls) for r in history_records),
                "retries_used": retry_stats.retries_used,
                "capacity_fast_retries": retry_stats.capacity_fast_retries,
                "requests": requests_count,
                "reasoning_output_tokens": reasoning_output_tokens,
            }
            if stateless_artifacts is not None:
                model_label = (
                    self.model
                    if isinstance(self.model, str)
                    else (getattr(self.model, "model_name", None) or str(self.model))
                )
                stateless_artifacts.save_report(
                    {
                        "backend": "api",
                        "model": model_label,
                        "stop_reason": stop_reason,
                        "stop_info": stop_info,
                        "finish_result": finish_result,
                        "error": error_text,
                        "elapsed_s": round(time.monotonic() - started, 4),
                        "stats": stats,
                        "retry_attempts": list(retry_stats.attempts),
                        "abnormal_finish_reasons": [
                            {"turn": turn, "finish_reason": reason}
                            for turn, reason in stateless_compaction.abnormal_finish_reasons
                        ],
                    }
                )
        else:
            stats = {
                "total_input_tokens": session.usage.input_tokens,
                "total_output_tokens": session.usage.output_tokens,
                "total_cached_input_tokens": session.usage.cache_read_tokens,
                "turns_used": toolkit.tool_calls_used,
                "tool_calls": adapter.tool_calls,
                "retries_used": retry_stats.retries_used,
                "requests": requests_count,
                "reasoning_output_tokens": reasoning_output_tokens,
            }

        return PlannerResult(
            finish_result=finish_result,
            messages=adapter.messages,
            stats=stats,
            error=error_text,
            stop_reason=stop_reason,
            stop_info=stop_info,
        )


def _build_model_settings(
    model: Model,
    max_tokens: int,
    reasoning_effort: str | None = None,
    *,
    parallel_tool_calls: bool = True,
    overrides: ModelRequestOverrides | None = None,
) -> ModelSettings:
    """Configure tool-call parallelism, overrides, and Anthropic prompt caching."""
    return build_model_settings(
        model,
        max_tokens,
        reasoning_effort,
        overrides=overrides,
        default_parallel_tool_calls=parallel_tool_calls,
    )


@asynccontextmanager
async def _async_timeout(delay: float | None) -> AsyncIterator[None]:
    """Python 3.10-compatible async timeout context manager."""
    from rpent.planner.stateless.retry import AsyncTimeout

    async with AsyncTimeout(delay):
        yield


class _StatelessTimeoutModel(WrapperModel):
    """Clamp per-turn timeouts against wall budget and track request/reasoning usage."""

    def __init__(
        self,
        wrapped: Model,
        *,
        budget: RetryBudget,
        turn_deadline_getter: Callable[[], float | None] | None = None,
    ) -> None:
        super().__init__(wrapped)
        self._budget = budget
        self._turn_deadline_getter = turn_deadline_getter
        self.requests = 0
        self.reasoning_output_tokens = 0

    def set_turn_deadline_getter(
        self, getter: Callable[[], float | None] | None
    ) -> None:
        self._turn_deadline_getter = getter

    def _compute_attempt_timeout_s(self) -> float | None:
        attempt_timeout_s, wall_detail = self._budget.compute_attempt_timeout_s()
        if wall_detail is not None:
            raise WallBudgetExhaustedError(wall_detail)
        if self._turn_deadline_getter is not None:
            deadline = self._turn_deadline_getter()
            if deadline is not None:
                remaining_turn = deadline - time.monotonic()
                if remaining_turn <= 0.0:
                    turn_budget = self._budget.turn_timeout_s
                    label = f"{turn_budget:g}s" if turn_budget is not None else "turn"
                    raise TimeoutError(f"turn timeout budget ({label}) exhausted")
                if attempt_timeout_s is None:
                    attempt_timeout_s = remaining_turn
                else:
                    attempt_timeout_s = min(attempt_timeout_s, remaining_turn)
        return attempt_timeout_s

    def _record_response_usage(self, response: ModelResponse | None) -> None:
        if response is None:
            return
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        details = getattr(usage, "details", None)
        if isinstance(details, dict):
            self.reasoning_output_tokens += int(details.get("reasoning_tokens") or 0)

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        attempt_timeout_s = self._compute_attempt_timeout_s()
        settings = dict(model_settings or {})
        if attempt_timeout_s is not None:
            settings["timeout"] = attempt_timeout_s
        self.requests += 1
        if attempt_timeout_s is not None:
            try:
                response = await asyncio.wait_for(
                    self.wrapped.request(messages, settings, model_request_parameters),
                    timeout=attempt_timeout_s,
                )
            except (asyncio.TimeoutError, TimeoutError):
                if self._budget.is_stopped():
                    raise asyncio.CancelledError from None
                raise
        else:
            response = await self.wrapped.request(
                messages, settings, model_request_parameters
            )
        self._record_response_usage(response)
        return response

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext | None = None,
    ) -> AsyncIterator[StreamedResponse]:
        attempt_timeout_s = self._compute_attempt_timeout_s()
        settings = dict(model_settings or {})
        if attempt_timeout_s is not None:
            settings["timeout"] = attempt_timeout_s
        self.requests += 1
        from rpent.planner.stateless.retry import AsyncTimeout

        stream_timeout = AsyncTimeout(attempt_timeout_s)
        try:
            async with stream_timeout:
                async with self.wrapped.request_stream(
                    messages,
                    settings,
                    model_request_parameters,
                    run_context,
                ) as stream:
                    try:
                        yield stream
                    finally:
                        with suppress(Exception):
                            self._record_response_usage(stream.get())
        except (asyncio.TimeoutError, TimeoutError):
            if stream_timeout.expired() and self._budget.is_stopped():
                raise asyncio.CancelledError from None
            raise


def _build_summary_model_settings(model: Model, max_tokens: int) -> ModelSettings:
    """Cap summary output tokens and disable optional thinking."""
    from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings

    summary_max_tokens = min(max_tokens, 4096)
    if isinstance(model, OpenAIChatModel) and not model.profile.get(
        "supports_thinking", False
    ):
        return OpenAIChatModelSettings(
            max_tokens=summary_max_tokens,
            openai_reasoning_effort="none",
        )
    return ModelSettings(max_tokens=summary_max_tokens, thinking=False)


_IMAGE_REF_RE = re.compile(r"See file [0-9a-f]{6}\.")
_ESTIMATED_IMAGE_TOKENS = 1_200


def _estimate_tokens(text: str) -> int:
    """Estimate text tokens while giving _ToolReturnImage refs realistic weight."""
    stripped, images = _IMAGE_REF_RE.subn("", text)
    return len(stripped) // 4 + images * _ESTIMATED_IMAGE_TOKENS


def _read_file_key(call: ToolCallPart) -> str | None:
    if call.tool_name != "read_text_file":
        return None
    path = call.args_as_dict().get("path")
    return str(path) if path else None


def _dedupe_leading_system_prompts(
    messages: list[ModelMessage],
) -> list[ModelMessage]:
    """Strip duplicates of leading system prompts from later request messages."""
    if len(messages) <= 1 or not isinstance(messages[0], ModelRequest):
        return messages
    leading = {
        part.content for part in messages[0].parts if isinstance(part, SystemPromptPart)
    }
    if not leading:
        return messages
    cleaned = [messages[0]]
    for msg in messages[1:]:
        if isinstance(msg, ModelRequest) and any(
            isinstance(part, SystemPromptPart) and part.content in leading
            for part in msg.parts
        ):
            parts = [
                part
                for part in msg.parts
                if not (isinstance(part, SystemPromptPart) and part.content in leading)
            ]
            if parts:
                cleaned.append(replace(msg, parts=parts))
        else:
            cleaned.append(msg)
    return cleaned


class _SummarizingCompaction(SummarizingCompaction):
    """Avoid repeating leading system prompts already copied into the summary."""

    async def compact(
        self, messages: list[ModelMessage], ctx: RunContext
    ) -> list[ModelMessage]:
        return _dedupe_leading_system_prompts(await super().compact(messages, ctx))


class _SlidingWindowCompaction(SlidingWindowCompaction):
    """Keep leading system prompts ahead of the receipt on fallback."""

    async def compact(
        self, messages: list[ModelMessage], ctx: RunContext
    ) -> list[ModelMessage]:
        leading_system: list[SystemPromptPart] = []
        if messages and isinstance(messages[0], ModelRequest):
            for part in messages[0].parts:
                if not isinstance(part, SystemPromptPart):
                    break
                leading_system.append(part)
        result = await super().compact(messages, ctx)
        if not leading_system or result == messages:
            return result
        return _dedupe_leading_system_prompts(
            [ModelRequest(parts=list(leading_system)), *result]
        )


def _build_compaction(
    model: Model,
    *,
    max_tokens: int,
    context_window: int | None = None,
) -> TieredCompaction:
    """Assemble tiered compaction: zero-LLM cleanup first, then incremental summary."""
    effective_window = (
        context_window
        if context_window is not None
        else resolve_context_window(model) or DEFAULT_CONTEXT_WINDOW
    )
    max_part_tokens = max(512, min(30_000, int(effective_window * 0.25)))
    min_clear_tokens = max(1, min(12_000, int(effective_window * 0.05)))
    keep_tokens = max(256, min(24_000, int(effective_window * 0.20)))
    return TieredCompaction(
        target_fraction=0.8,
        context_window=context_window,
        tokenizer=_estimate_tokens,
        tiers=[
            ClampOversizedMessages(
                max_part_tokens=max_part_tokens,
                tokenizer=_estimate_tokens,
            ),
            DeduplicateFileReads(
                file_key=_read_file_key,
                tokenizer=_estimate_tokens,
            ),
            ClearToolResults(
                max_tokens=1,
                keep_pairs=6,
                min_clear_tokens=min_clear_tokens,
                tokenizer=_estimate_tokens,
            ),
            FallbackCompaction(
                fallback_on=(
                    ModelAPIError,
                    FallbackExceptionGroup,
                    UsageLimitExceeded,
                    UnexpectedModelBehavior,
                ),
                fallback_chain=[
                    _SummarizingCompaction(
                        model=model,
                        model_settings=_build_summary_model_settings(model, max_tokens),
                        max_messages=1,
                        keep_messages=16,
                        keep_tokens=keep_tokens,
                        summary_prompt=API_COMPACTION_SUMMARY_PROMPT,
                        incremental=True,
                        receipts=True,
                        preserve_first_user_message=True,
                        keep_user_messages=False,
                        tool_return_max_chars=1500,
                        event_stream_handler=drain_summary_events,
                        tokenizer=_estimate_tokens,
                    ),
                    _SlidingWindowCompaction(
                        max_messages=1,
                        keep_messages=16,
                        keep_tokens=keep_tokens,
                        receipts=True,
                        preserve_first_user_message=True,
                        tokenizer=_estimate_tokens,
                    ),
                ],
            ),
        ],
    )


class _ConversationAgent(WrapperAgent):
    """Preserve completed operations across failed and cancelled runs.

    This checkpoint takes precedence over the CLI's last successful history.
    """

    def __init__(self, agent: Agent) -> None:
        super().__init__(agent)
        self.history: list[ModelMessage] | None = None

    @asynccontextmanager
    async def iter(
        self,
        user_prompt: str | Sequence[UserContent] | None = None,
        *,
        message_history: Sequence[ModelMessage] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[AgentRun]:
        run: AgentRun | None = None
        try:
            async with self.wrapped.iter(
                user_prompt,
                message_history=(
                    self.history if self.history is not None else message_history
                ),
                **kwargs,
            ) as run:
                yield run
        finally:
            # Read after the SDK exits so cancellation cleanup is included.
            if run is not None:
                self.history = run.all_messages()


class _ToolReturnImage(BinaryContent):
    """Represent the image by its file reference when Harness 0.53 sizes a tool result."""

    def __repr__(self) -> str:
        return f"See file {self.identifier}."


class _HarnessToolkit(FunctionToolset):
    """Expose Toolkit tools and a read-only image artifact reader."""

    def __init__(
        self,
        toolkit: Toolkit,
        *,
        dashboard_events: DashboardEventSink,
        no_images: bool,
        capture: CapturingModel | None = None,
        include_read_image: bool = True,
    ) -> None:
        super().__init__(id="rpent")
        self.toolkit = toolkit
        self.dashboard_events = dashboard_events
        self.no_images = no_images
        self.capture = capture
        self.finish_result: dict[str, Any] | None = None
        self.tool_calls = 0
        self.messages: list[dict[str, Any]] = []
        self.stopping = threading.Event()
        self.external_stopping = threading.Event()
        self.validators: dict[str, Draft202012Validator] = {}
        self.output_types: list[Any] = [str]
        if include_read_image:
            self.add_tool(Tool(self.read_image, takes_ctx=True, sequential=True))
        for declaration in toolkit.list_tools():
            spec = {
                "name": declaration.name,
                "description": declaration.description,
                "input_schema": substitute(declaration.input_schema),
            }
            name = declaration.name
            self.validators[name] = Draft202012Validator(spec["input_schema"])
            if name == "finish":
                # Eager annotations bind this toolkit's schema to the output
                # function. Keep this module free of postponed annotations.
                FinishArguments = StructuredDict(
                    spec["input_schema"], name="FinishArguments"
                )

                async def finish(
                    ctx: RunContext, arguments: FinishArguments
                ) -> dict[str, Any]:
                    with self.capture.tool(ctx) if self.capture else nullcontext():
                        result = await self.execute("finish", arguments, ctx)
                        verdict = finish_payload("finish", result.data)
                        if verdict is None:
                            raise ModelRetry(self._text(result))
                        self.finish_result = verdict
                        if self.capture is not None:
                            self.capture.feedback(ctx, "json", verdict)
                        return verdict

                self.output_types.append(
                    ToolOutput(
                        finish, name="finish", description=spec.get("description")
                    )
                )
            else:
                self.add_tool(
                    Tool.from_schema(
                        partial(self.call, name),
                        name=name,
                        description=spec.get("description"),
                        json_schema=spec["input_schema"],
                        takes_ctx=True,
                    )
                )

    async def read_image(
        self, ctx: RunContext, name: str, step: int = -1
    ) -> ToolReturn:
        """Read a saved image by artifact filename and step (-1 selects the latest)."""
        with self.capture.tool(ctx) if self.capture else nullcontext():
            self._record_call("read_image", {"name": name, "step": step}, ctx)
            worker = asyncio.create_task(
                asyncio.to_thread(self._read_image, name, step)
            )
            try:
                result = await asyncio.shield(worker)
            except asyncio.CancelledError:
                await _wait_for_cleanup(worker)
                raise
            self._record_result("read_image", ctx, json.dumps(result.return_value))
            if self.capture is not None:
                self.capture.feedback(ctx, "pydantic_ai.tool_return", result)
            return result

    def _read_image(self, name: str, step: int) -> ToolReturn:
        """Resolve an image in the step store, returning artifact errors to the model."""
        capture = current_tool_call.get()
        try:
            with self.toolkit.tool_operation(readonly=True):
                if capture is not None:
                    capture.start()
                state = self.toolkit.state
                record = state.get(step)
                path = state.artifact_path(name, step=record.step_idx)
                if name not in record.artifacts or not path.is_file():
                    raise FileNotFoundError(
                        f"image artifact {name!r} is not available at step {step}"
                    )
                if path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
                    raise ValueError(f"artifact {name!r} is not an image")
                metadata = {"artifact": name, "step": record.step_idx}
                if self.no_images:
                    result = ToolReturn(
                        return_value={
                            **metadata,
                            "notice": "Image omitted: --no-images is enabled.",
                        }
                    )
                else:
                    image = BinaryContent(
                        data=state.load_bytes(name, step=record.step_idx),
                        media_type=(
                            "image/jpeg"
                            if path.suffix.lower() in {".jpg", ".jpeg"}
                            else "image/png"
                        ),
                    )
                    result = ToolReturn(return_value=metadata, content=[image])
        except Exception as exc:
            result = ToolReturn(return_value={"error": str(exc)})
        if capture is not None:
            capture.result(sdk_payload("pydantic_ai.tool_return", result))
            capture.finish("failed" if "error" in result.return_value else "completed")
        return result

    async def execute(
        self, name: str, arguments: dict[str, Any], ctx: RunContext
    ) -> ToolResult:
        """Validate and run one physical operation, retaining cancellation ownership."""
        error = next(self.validators[name].iter_errors(arguments), None)
        if error is not None:
            raise ModelRetry(f"Invalid arguments for {name}: {error.message}")
        self._record_call(name, arguments, ctx)
        try:
            result = await execute_tool(self.toolkit, name, arguments)
        except asyncio.CancelledError:
            self.stopping.set()
            raise
        self._record_result(name, ctx, self._text(result))
        if self.stopping.is_set():
            # End inside CallToolsNode so the SDK records an interrupted batch
            # before it can consume queued messages in the next request node.
            ctx.cancel()
            raise asyncio.CancelledError
        return result

    def _record_call(
        self, name: str, arguments: dict[str, Any], ctx: RunContext
    ) -> None:
        if self.stopping.is_set():
            # Toolkit draining can finish before Dashboard sends its token.
            # Mark this as application cancellation so the SDK raises RunCancelled.
            ctx.cancel()
            raise asyncio.CancelledError
        self.dashboard_events.emit(
            TranscriptEvent({"type": "tool_call", "tool": name, "args": arguments})
        )
        self.tool_calls += 1

    def _record_result(self, name: str, ctx: RunContext, text: str) -> None:
        self.messages.append(
            {
                "role": "tool",
                "name": name,
                "tool_call_id": ctx.tool_call_id,
                "content": text,
            }
        )
        self.dashboard_events.emit(
            TranscriptEvent({"type": "tool_result", "tool": name, "result": text})
        )

    async def call(self, name: str, ctx: RunContext, /, **arguments: Any) -> ToolReturn:
        """Return native multimodal content for an ordinary tool."""
        with self.capture.tool(ctx) if self.capture else nullcontext():
            result = await self.execute(name, arguments, ctx)
            if verdict := finish_payload(name, result.data):
                self.finish_result = self.finish_result or verdict
            content: list[str | BinaryContent] = [result.to_text()]
            for image in result.images:
                content.append(
                    "[Image omitted: --no-images is enabled.]"
                    if self.no_images
                    else _ToolReturnImage(data=image, media_type="image/png")
                )
            result = ToolReturn(return_value=content)
            if self.capture is not None:
                self.capture.feedback(ctx, "pydantic_ai.tool_return", result)
            return result

    def cancel_active_and_wait(self) -> bool:
        """Stop admitting tools before requesting physical cancellation."""
        self.external_stopping.set()
        self.stopping.set()
        drained = self.toolkit.cancel_active_and_wait()
        return True if drained is None else bool(drained)

    @staticmethod
    def _text(result: ToolResult) -> str:
        return result.to_text()


class _Session(AbstractCapability):
    """Track native runs and bridge Dashboard input and events.

    This capability observes public lifecycle boundaries; it never replaces a
    graph node or mutates message history. The conversation driver starts a new
    native run only for a follow-up after completion or interruption.
    """

    def __init__(
        self,
        toolkit: _HarnessToolkit,
        conversation_id: str,
        *,
        interactive: bool = False,
        stateless: bool = False,
        request_limit: int | None = None,
        stateless_compaction: StatelessCompaction | None = None,
    ) -> None:
        self.toolkit = toolkit
        self.conversation_id = conversation_id
        self.limits = UsageLimits(request_limit=request_limit)
        self.usage = RunUsage()
        self.interactive = interactive
        self._stateless = stateless
        self._stateless_compaction = stateless_compaction
        self.diagnostics: list[str] = []
        self.stop_info: dict[str, Any] | None = None
        self.stop_reason = "stopped"
        self.cleanup_complete = True
        self._closing = False
        self.control: PlannerInteractionControl | None = None
        self.inbox: asyncio.Queue[DashboardMessage] = asyncio.Queue()
        self.enqueued: dict[str, DashboardMessage] = {}
        self.run_done = asyncio.Event()
        self.run_done.set()
        self.cancellation: CancellationToken | None = None
        self.completions = 0

    def record_failure(self, exc: Exception, *, cleanup: bool = False) -> None:
        """Keep independent diagnostics, including errors raised while stopping."""
        if (
            not cleanup
            and isinstance(exc, UnexpectedModelBehavior)
            and _is_response_truncation(exc)
        ):
            if self.stop_info is None:
                self.stop_reason = "response_truncated"
            diagnostic = f"planner response truncated (length): {exc}"
        elif not cleanup and isinstance(exc, UsageLimitExceeded):
            diagnostic = f"{type(exc).__name__}: {exc}"
            if self.stop_info is None:
                self.stop_reason = "request_limit"
                self.stop_info = build_stop_info(
                    reason="request_limit",
                    category="budget",
                    detail=diagnostic,
                )
        else:
            self.stop_reason = "planner_error"
            diagnostic = f"{type(exc).__name__}: {exc}"
            self.stop_info = {
                **(self.stop_info or {}),
                "reason": "planner_error",
                "category": "error",
                "allow_new_session": False,
            }
            if cleanup:
                self.cleanup_complete = False
                self.stop_info["cleanup_complete"] = False
        if diagnostic not in self.diagnostics:
            self.diagnostics.append(diagnostic)

    async def wrap_run(
        self, ctx: RunContext, *, handler: WrapRunHandler
    ) -> AgentRunResult:
        if self._closing:
            raise asyncio.CancelledError
        if self.toolkit.finish_result is not None:
            raise UserError("The task has finished. Use /exit to close the session.")
        self.toolkit.toolkit.resume_calls()
        self.toolkit.stopping.clear()
        self.stop_info = None
        self.diagnostics.clear()
        if self.interactive and ctx.prompt:
            self.emit_user(ctx.prompt)
        try:
            result = await handler()
            if not self._closing:
                self.stop_reason = (
                    "finish"
                    if self.toolkit.finish_result is not None
                    else "model_output"
                )
            return result
        except ToolLimitExceeded:
            # The native CLI catches run exceptions before _solve can see them.
            if not self._closing:
                self.stop_reason = "tool_limit"
            raise
        except RunCancelled:
            if not self._closing:
                self.stop_reason = "cancelled"
            raise
        except WallBudgetExhaustedError as exc:
            if not self._closing:
                self.stop_reason = exc.stop_reason
            detail = format_wall_budget_detail(exc)
            if exc.retry_blocked and detail not in self.diagnostics:
                self.diagnostics.append(detail)
            raise
        except Exception as exc:
            self.record_failure(exc, cleanup=self._closing)
            raise
        finally:
            # clai also keeps its own per-run usage for /usage. Observe it without
            # replacing the SDK's counters, including failed/interrupted runs.
            self.usage.incr(ctx.usage)
            self.emit_usage()
            if self.toolkit.capture is not None:
                self.toolkit.capture.settle(
                    ctx.run_id, "SDK run ended before dispatch."
                )

    async def before_model_request(
        self, ctx: RunContext, request_context: ModelRequestContext
    ) -> ModelRequestContext:
        if self.toolkit.toolkit.tool_limit_reached:
            message = "RPent tool-call budget exhausted."
            if self.interactive:
                message += " Use /exit to close the session."
            raise ToolLimitExceeded(message)
        if self.toolkit.capture is not None:
            self.toolkit.capture.before_request(ctx)
        return request_context

    async def before_node_run(self, ctx: RunContext, *, node: AgentNode) -> AgentNode:
        if self.toolkit.stopping.is_set():
            # Dashboard drains physical calls before awaiting the SDK interrupt.
            # Do not deliver queued input during that drain.
            ctx.cancel()
            return node
        if not isinstance(node, ModelRequestNode):
            return node
        if not ctx.messages and ctx.prompt:
            # The SDK puts the task last. Keep it with the context during compaction.
            parts = list(node.request.parts)
            parts.insert(-1, UserPromptPart(render_environment_context()))
            node.request.parts = parts
        while not self.inbox.empty():
            submission = self.inbox.get_nowait()
            enqueue_id = ctx.enqueue(submission.text)
            if enqueue_id is not None:
                self.enqueued[enqueue_id] = submission
                self.completions += 1
        return node

    async def after_node_run(
        self, ctx: RunContext, *, node: AgentNode, result: NodeResult
    ) -> NodeResult:
        if isinstance(node, ModelRequestNode) and isinstance(result, CallToolsNode):
            # Retain completed turns even when request history is later compacted.
            content: list[dict[str, Any]] = []
            for part in result.model_response.parts:
                if isinstance(part, TextPart) and part.content:
                    content.append({"type": "text", "text": part.content})
                elif isinstance(part, ThinkingPart) and part.content:
                    content.append({"type": "thinking", "thinking": part.content})
                elif isinstance(part, ToolCallPart):
                    try:
                        tool_input = part.args_as_dict()
                    except (ValueError, TypeError, AssertionError):
                        tool_input = {"_raw_args": part.args}
                    content.append(
                        {
                            "type": "tool_use",
                            "id": part.tool_call_id,
                            "name": part.tool_name,
                            "input": tool_input,
                        }
                    )
            self.toolkit.messages.append({"role": "assistant", "content": content})
        if isinstance(node, CallToolsNode) and self.toolkit.capture is not None:
            self.toolkit.capture.settle(
                ctx.run_id,
                "SDK rejected the call or skipped it after final output.",
                ctx.run_step,
            )
        if isinstance(node, (ModelRequestNode, CallToolsNode)):
            self.emit_usage(self.usage + ctx.usage)
        if (
            isinstance(result, ModelRequestNode)
            and self.toolkit.finish_result is not None
        ):
            return End(FinalResult(self.toolkit.finish_result))
        return result

    @on_event(EnqueuedMessagesEvent)
    async def acknowledge_enqueued(
        self, ctx: RunContext, event: EnqueuedMessagesEvent
    ) -> None:
        submission = self.enqueued.pop(event.enqueue_id, None)
        if submission is not None and self.control is not None:
            if self.toolkit.stopping.is_set():
                self.control.message_discarded(submission.message_id)
            else:
                self.control.message_started(submission.message_id, submission.text)

    @on_event(PartEndEvent)
    async def emit_part(self, ctx: RunContext, event: PartEndEvent) -> None:
        part = event.part
        if not isinstance(part, (TextPart, ThinkingPart)) or not part.content:
            return
        kind = "thinking" if isinstance(part, ThinkingPart) else "text"
        self.toolkit.dashboard_events.emit(
            TranscriptEvent({"type": kind, "text": part.content})
        )
        if not self.interactive:
            logger.info("[%s] %s", kind, part.content)

    @on_event(ContextUsageEvent)
    async def log_context_usage(
        self, ctx: RunContext, event: ContextUsageEvent
    ) -> None:
        logger.debug(
            "context usage: %d/%d (%.0f%%, resolved=%s)",
            event.used_tokens,
            event.window_tokens,
            event.fraction * 100,
            event.resolved,
        )

    def emit_user(self, text: str) -> None:
        self.toolkit.messages.append({"role": "user", "content": text})
        self.toolkit.dashboard_events.emit(
            TranscriptEvent({"type": "user", "text": text})
        )

    def emit_usage(self, usage: RunUsage | None = None) -> None:
        if usage is None:
            usage = self.usage
        if self._stateless_compaction is not None:
            tool_calls = sum(
                len(record.calls)
                for record in self._stateless_compaction.history.records
            )
        else:
            tool_calls = self.toolkit.tool_calls
        self.toolkit.dashboard_events.emit(
            UsageEvent(
                inp=usage.input_tokens,
                out=usage.output_tokens,
                tool_calls=tool_calls,
            )
        )

    async def submit(self, message: DashboardMessage) -> int:
        self.inbox.put_nowait(message)
        return 1

    async def interrupt(self) -> int:
        """Discard unstarted submissions, then cancel and drain the native run."""
        discarded = self.inbox.qsize()
        while not self.inbox.empty():
            submission = self.inbox.get_nowait()
            if self.control is not None:
                self.control.message_discarded(submission.message_id)
        if self.cancellation is not None:
            self.cancellation.cancel()
            await self.run_done.wait()
        # The run accounts for its own completion and SDK-enqueued messages.
        # Only submissions that never entered it need to be subtracted here.
        return discarded

    async def run_cli(self, agent: _ConversationAgent, prompt: str) -> None:
        """Run the preset task, then hand its history to the native CLI."""
        from rich.console import Console

        console = Console()
        console.print("Task context:\n" + prompt, markup=False, highlight=False)
        if self._stateless:
            console.print("Starting the stateless task.", markup=False)
        else:
            console.print(
                "Starting the task. You can enter follow-up instructions after it "
                "responds, or use /exit to close.",
                markup=False,
            )
        with console.status("Running task…"):
            result = await agent.run(
                prompt,
                conversation_id=self.conversation_id,
                usage_limits=self.limits,
            )
        console.print(result.output, markup=False, highlight=False)
        if self._stateless:
            return
        await agent.to_cli(
            prog_name="rpent",
            message_history=result.all_messages(),
            usage_limits=self.limits,
        )

    async def run(self, agent: _ConversationAgent, prompt: str) -> None:
        tasks: list[asyncio.Task] = []
        try:
            if self.interactive:
                await self.run_cli(agent, prompt)
                return
            if self.control is None:
                self.emit_user(prompt)
                await self._run_conversation(agent, prompt)
                return
            await self.control.start()
            tasks = [
                asyncio.create_task(self.control.run(self)),
                asyncio.create_task(self._run_conversation(agent, prompt)),
            ]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                tasks.remove(task)
                await task
        finally:
            self._closing = True
            self.toolkit.stopping.set()
            if self.cancellation is not None:
                self.cancellation.cancel()
            try:
                if self.control is not None:
                    self.control.end()
            except Exception as exc:
                self.record_failure(exc, cleanup=True)
            try:
                drained = await cancel_and_wait(self.toolkit.cancel_active_and_wait)
                if drained is False:
                    self.cleanup_complete = False
                    if self._stateless:
                        underlying_toolkit = getattr(
                            self.toolkit, "toolkit", self.toolkit
                        )
                        mark_unreaped = getattr(
                            underlying_toolkit, "mark_worker_unreaped", None
                        )
                        if callable(mark_unreaped):
                            mark_unreaped()
                    if self.stop_info is not None:
                        updated_stop_info = {
                            **self.stop_info,
                            "cleanup_complete": False,
                            "allow_new_session": False,
                        }
                        if self._stateless:
                            updated_stop_info["execution_certain"] = False
                        self.stop_info = updated_stop_info
            except Exception as exc:
                self.record_failure(exc, cleanup=True)
                if self._stateless:
                    underlying_toolkit = getattr(self.toolkit, "toolkit", self.toolkit)
                    mark_unreaped = getattr(
                        underlying_toolkit, "mark_worker_unreaped", None
                    )
                    if callable(mark_unreaped):
                        mark_unreaped()
            finally:
                for task in tasks:
                    task.cancel()
                outcomes = await asyncio.gather(*tasks, return_exceptions=True)
                for outcome in outcomes:
                    if isinstance(outcome, Exception):
                        self.record_failure(outcome, cleanup=True)

    async def _run_conversation(self, agent: _ConversationAgent, prompt: str) -> None:
        """Run the SDK, then wait for Dashboard follow-ups in the same conversation."""
        while True:
            self.cancellation = CancellationToken()
            self.run_done.clear()
            self.completions = 1
            try:
                await agent.run(
                    prompt,
                    usage_limits=self.limits,
                    conversation_id=self.conversation_id,
                    cancellation_token=self.cancellation,
                )
            except RunCancelled:
                if not self._closing:
                    self.stop_reason = "cancelled"
            finally:
                self.cancellation = None
                self.run_done.set()
                if self.control is not None:
                    for pending in self.enqueued.values():
                        self.control.message_discarded(pending.message_id)
                self.enqueued.clear()
            if (
                self._closing
                or self._stateless
                or self.toolkit.finish_result is not None
                or self.control is None
            ):
                return
            if self.toolkit.toolkit.tool_limit_reached:
                self.stop_reason = "tool_limit"
                return
            for _ in range(self.completions):
                # run_done already released interrupt(); wait for its input
                # cleanup before consuming the next conversation submission.
                await self.control.complete(self, wait_for_interrupt=True)
            submission = await self.inbox.get()
            self.control.message_started(submission.message_id, submission.text)
            prompt = submission.text
