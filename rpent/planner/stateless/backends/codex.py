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

"""Native async stateless code-submission backend over ephemeral Codex SDK threads."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import json
import math
import os
import tempfile
import threading
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from rpent.dashboard.events import NullDashboardEventSink
from rpent.planner._codex_shared import _extract_text, _extract_usage_tuple
from rpent.planner.base import CODEX_SANDBOX_CHOICES, REASONING_EFFORTS
from rpent.planner.stateless import contracts as _contracts
from rpent.planner.stateless.backends._codex_config import build_stateless_codex_config
from rpent.planner.stateless.contracts import (
    PYTHON_TOOL_DESCRIPTION,
    PYTHON_TOOL_NAME,
    PYTHON_TOOL_SCHEMA,
    BackendTurnResult,
    CodeSubmission,
    TurnImage,
)
from rpent.planner.stateless.policy_tools import reject_stateless_codex_operator_tools
from rpent.planner.stateless.retry import classify_codex_error
from rpent.planner.utils.sdk import (
    get_field,
    json_object,
    jsonable,
    status_field,
    unwrap,
)
from rpent.prompt.stateless_code import adapt_stateless_system_prompt
from rpent.tools.base import ToolResult, tool
from rpent.tools.toolkit import Toolkit
from rpent.utils.logging import get_logger

logger = get_logger("stateless.backends.codex")

DEFAULT_CODEX_STATELESS_EFFORT = "high"
DEFAULT_CODEX_TURN_TIMEOUT_S: float = float(
    getattr(_contracts, "DEFAULT_CODEX_TURN_TIMEOUT_S", 1800.0)
)
_POST_INTERRUPT_TIMEOUT_S = 15.0
_CLEANUP_TIMEOUT_S = 5.0
_STREAM_CLEANUP_GRACE_S = 0.1


class _TurnCancelledError(Exception):
    """Internal signal raised when cancel_event interrupts an async wait."""


class _ResetCleanupError(RuntimeError):
    """Non-retryable host error raised when runtime reset teardown fails."""


@dataclass
class _McpStartup:
    """Handshake between the thread starting the MCP server and its stopper."""

    cancel: threading.Event = field(default_factory=threading.Event)
    begun: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)


def _accepted_snapshot(sub: CodeSubmission) -> tuple[dict[str, Any] | None, str | None]:
    if sub.accepted is None or sub.value is None:
        return None, None
    return dict(sub.accepted), sub.value["code"]


async def _cancel_and_reap(task: asyncio.Task[Any], grace_s: float) -> bool:
    """Cancel ``task`` and wait up to ``grace_s``; return True if it finished."""
    if not task.done():
        task.cancel()
        await asyncio.wait((task,), timeout=grace_s)
    if task.done():
        with contextlib.suppress(asyncio.CancelledError, Exception):
            task.result()
        return True
    return False


async def _await_bounded(
    coro: Any, *, timeout_s: float, grace_s: float = _STREAM_CLEANUP_GRACE_S
) -> bool:
    """Await ``coro`` within ``timeout_s``; return True only if it finished in time."""
    task: asyncio.Task[Any] = asyncio.create_task(coro)
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout_s)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if task in done:
        task.result()
        return True
    await _cancel_and_reap(task, min(grace_s, timeout_s))
    return False


async def _wait_task_or_cancel(
    task: asyncio.Task[Any], cancel_event: asyncio.Event | None, remaining: float | None
) -> str:
    """Wait for ``task`` up to ``remaining`` seconds unless ``cancel_event`` fires."""
    cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event else None
    wait_set = (task, cancel_task) if cancel_task is not None else (task,)
    try:
        done, _ = await asyncio.wait(
            wait_set, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        if cancel_task is not None:
            await _cancel_and_reap(cancel_task, _STREAM_CLEANUP_GRACE_S)
    if task in done:
        return "done"
    return "cancelled" if (cancel_event and cancel_event.is_set()) else "timeout"


def _check_cancel_deadline(
    cancel_event: asyncio.Event | None,
    deadline: float | None,
    loop: asyncio.AbstractEventLoop,
) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise _TurnCancelledError
    if deadline is not None and loop.time() >= deadline:
        raise asyncio.TimeoutError


async def _await_with_cancel_and_deadline(
    coro: Any,
    cancel_event: asyncio.Event | None,
    deadline: float | None,
    loop: asyncio.AbstractEventLoop,
) -> Any:
    """Await ``coro`` bounded by both ``cancel_event`` and ``deadline``."""
    remaining = None if deadline is None else deadline - loop.time()
    cancelled = cancel_event is not None and cancel_event.is_set()
    if cancelled or (remaining is not None and remaining <= 0):
        if inspect.iscoroutine(coro):
            coro.close()
        raise _TurnCancelledError if cancelled else asyncio.TimeoutError
    op_task: asyncio.Task[Any] = asyncio.create_task(coro)
    try:
        outcome = await _wait_task_or_cancel(op_task, cancel_event, remaining)
    except asyncio.CancelledError:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(
                _cancel_and_reap(
                    op_task, min(_STREAM_CLEANUP_GRACE_S, _CLEANUP_TIMEOUT_S)
                )
            )
        raise
    if outcome == "done":
        return op_task.result()
    await _cancel_and_reap(op_task, min(_STREAM_CLEANUP_GRACE_S, _CLEANUP_TIMEOUT_S))
    raise _TurnCancelledError if outcome == "cancelled" else asyncio.TimeoutError


class _SubmissionBridgeToolkit(Toolkit):
    """Single-tool MCP bridge exposing only ``python(code)`` for validation."""

    def __init__(self, submission: CodeSubmission) -> None:
        self._submission = submission
        super().__init__(
            dashboard_events=NullDashboardEventSink(), state=None, memory=None
        )
        self.add_tool(
            replace(
                self.python,
                description=PYTHON_TOOL_DESCRIPTION,
                _input_schema=dict(PYTHON_TOOL_SCHEMA),
            )
        )

    def _register_common_tools(self) -> None:
        return None

    def list_tools(self):
        return tuple(self._tools.values())

    @tool(readonly=True)
    def python(self, code: str) -> ToolResult:
        """Submit one Python cell for host validation and queued execution."""
        return self.execute_tool(PYTHON_TOOL_NAME, {"code": code})

    def execute_tool(self, name: str, input_dict: dict[str, Any]) -> ToolResult:
        return ToolResult(data=self._submission.submit(name, input_dict))


@dataclass
class _CodexTurnState:
    """Mutable per-turn telemetry and stream outcome collected from Codex events."""

    usage: tuple[int, int, int, int] = (0, 0, 0, 0)
    seen_usage: set[tuple[int, int, int, int]] = field(default_factory=set)
    usage_detail: dict[str, Any] | None = None
    reasoning_items: list[dict[str, Any]] = field(default_factory=list)
    reasoning_deltas: dict[str, list[str]] = field(default_factory=dict)
    agent_texts: list[str] = field(default_factory=list)
    stream_error: str | None = None
    stream_error_payload: Any = None
    turn_failed_msg: str | None = None
    turn_failed_payload: Any = None
    last_retry_error: str | None = None
    retry_count: int = 0
    terminal_status: str | None = None
    accepted_tool_call_id: str | None = None
    gate_opened: bool = False
    thread_id: str | None = None
    turn_id: str | None = None
    interrupt_sent: bool = False
    interrupted_after_accept: bool = False
    accepted_confirmed: bool = False
    capacity_fast_aborted: bool = False
    turn_finished: bool = False
    timed_out: bool = False
    cleanup_incomplete: bool = False

    def _flush_partial_reasoning(self) -> None:
        for item_key, parts in self.reasoning_deltas.items():
            if text := "".join(parts).strip():
                entry: dict[str, Any] = {"text": text, "partial": True}
                if item_key != "_default":
                    entry["id"] = item_key
                self.reasoning_items.append(entry)
        self.reasoning_deltas.clear()

    def _update_usage(self, usage: Any) -> None:
        if usage is None:
            return
        if isinstance(dumped := jsonable(usage), dict) and dumped:
            self.usage_detail = dumped
        key = _extract_usage_tuple(usage)
        if any(key) and key not in self.seen_usage:
            self.seen_usage.add(key)
            self.usage = key

    def _apply_turn_completed(self, payload: Any, *, capture_error: bool) -> None:
        self.turn_finished = True
        turn_obj = get_field(payload, "turn")
        self.terminal_status = status_field(turn_obj)
        self._update_usage(
            get_field(turn_obj, "token_usage") or get_field(turn_obj, "usage")
        )
        if capture_error and self.terminal_status == "failed":
            err_obj = get_field(turn_obj, "error")
            self.turn_failed_payload = err_obj
            msg = str(get_field(err_obj, "message", err_obj or "Codex turn failed"))
            details = get_field(err_obj, "additional_details")
            self.turn_failed_msg = (
                f"{msg}: {details}" if details and str(details) not in msg else msg
            )

    def _build_result(
        self,
        submission: CodeSubmission,
        elapsed_s: float,
        *,
        code: str | None = None,
        include_assistant_text: bool = False,
        extra_meta: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> BackendTurnResult:
        self._flush_partial_reasoning()
        metadata: dict[str, Any] = {
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "terminal_status": self.terminal_status,
            "retries": self.retry_count,
            "usage_observed": bool(self.seen_usage),
            **({"reasoning": self.reasoning_items} if self.reasoning_items else {}),
            **({"usage_detail": self.usage_detail} if self.usage_detail else {}),
            **({"cleanup_incomplete": True} if self.cleanup_incomplete else {}),
            **(extra_meta or {}),
        }
        inp, cached, out, reasoning = self.usage
        text = (
            "\n".join(self.agent_texts)
            if include_assistant_text and self.agent_texts
            else None
        )
        return BackendTurnResult(
            code=code,
            input_tokens=inp,
            cached_input_tokens=cached,
            output_tokens=out,
            reasoning_output_tokens=reasoning,
            requests=len(self.seen_usage),
            submission_attempts=tuple(submission.attempts),
            assistant_text=text,
            elapsed_s=elapsed_s,
            metadata=metadata,
            **kwargs,
        )


def _classify_turn_failure(
    state: _CodexTurnState, turn_error: str
) -> tuple[bool, bool, dict[str, Any]]:
    """Classify a terminal stream/turn error into ``(retryable, is_capacity, meta)``."""
    kind, capacity = classify_codex_error(
        state.turn_failed_payload,
        state.stream_error_payload,
        turn_error,
        state.stream_error,
    )
    if kind == "non_retryable":
        return False, False, {}
    retryable = capacity or kind == "transient" or state.retry_count > 0
    if capacity:
        return retryable, True, {"retry_kind": "capacity_fast_retry"}
    return retryable, False, ({"retry_kind": "timeout_or_other"} if retryable else {})


class CodexStatelessBackend:
    """Native async stateless submission backend over ephemeral Codex SDK threads."""

    transport_name = "codex"
    supports_operator_tools: bool = False

    def __init__(
        self,
        *,
        model: str | None = None,
        reasoning_effort: str = DEFAULT_CODEX_STATELESS_EFFORT,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout_s: float = DEFAULT_CODEX_TURN_TIMEOUT_S,
        sandbox: str = "read-only",
        no_images: bool = False,
        cwd: str | Path | None = None,
    ) -> None:
        if reasoning_effort not in REASONING_EFFORTS:
            raise ValueError(f"unsupported reasoning effort: {reasoning_effort}")
        if sandbox not in CODEX_SANDBOX_CHOICES:
            raise ValueError(f"unsupported sandbox: {sandbox}")
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be finite and positive")

        self.model = model or os.environ.get("CODEX_MODEL") or None
        self.model_name = self.model or ""
        self.reasoning_effort = reasoning_effort
        self.base_url = base_url or os.environ.get("CODEX_BASE_URL") or None
        self.api_key = api_key or os.environ.get("CODEX_API_KEY") or None
        self.service_tier = os.environ.get("CODEX_SERVICE_TIER") or None
        self.timeout_s = float(timeout_s)
        self.sandbox = sandbox
        self.no_images = no_images
        self._explicit_cwd = str(Path(cwd).resolve()) if cwd is not None else None
        self._submission = CodeSubmission()
        self._turn_lock = threading.Lock()
        self._mcp_stop_lock = threading.Lock()
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        self._mcp_server: Any = None
        self._mcp_startup: _McpStartup | None = None
        self._codex: Any = None
        self._needs_reset = False
        self._cancelled = False
        self._closed = False
        self._active_loop: asyncio.AbstractEventLoop | None = None
        self._cancel_event: asyncio.Event | None = None
        self._capture_state: Any = None
        self._trace_root: Path | None = None

    def validate_policy_tools(self, policy_tools: Any) -> None:
        """Reject unsupported operator tools before starting a stateless Codex solve."""
        reject_stateless_codex_operator_tools(policy_tools)

    def adapt_system_prompt(self, raw_system_prompt: str) -> str:
        """Adapt the shared stateless system prompt for Codex MCP transport."""
        if not raw_system_prompt:
            return ""
        return adapt_stateless_system_prompt(
            raw_system_prompt,
            transport="codex",
            python_tool_format=False,
        )

    def attach_capture(
        self, state: Any | None, conversation_id: str = ""
    ) -> None:
        """Enable native Codex rollout tracing for ``--record-trajectory``."""
        del conversation_id
        if state is None or state.get_task() is None:
            self._capture_state = None
            self._trace_root = None
            return
        self._capture_state = state
        self._trace_root = state.trajectory_dir / "codex" / uuid.uuid4().hex

    def _resolve_cwd(self) -> str:
        if self._explicit_cwd is not None:
            return self._explicit_cwd
        if self._temp_dir is None:
            self._temp_dir = tempfile.TemporaryDirectory(
                prefix="rpent_stateless_codex_"
            )
        return self._temp_dir.name

    def cancel(self) -> None:
        with self._turn_lock:
            self._cancelled = True
            cancel_event, loop = self._cancel_event, self._active_loop
        self._submission.close()
        if cancel_event is not None and loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(cancel_event.set)

    @staticmethod
    async def _safe_interrupt(turn: Any, *, timeout_s: float | None = None) -> bool:
        effective = _CLEANUP_TIMEOUT_S if timeout_s is None else max(0.01, timeout_s)
        try:
            if await _await_bounded(turn.interrupt(), timeout_s=effective):
                return True
            logger.warning("Codex turn.interrupt() timed out after %.1fs", effective)
            return False
        except Exception as exc:
            if getattr(exc, "message", None) != "no active turn to interrupt":
                logger.warning("Codex turn.interrupt() failed: %s", exc)
            return False

    async def _interrupt_once(self, turn_obj: Any, state: _CodexTurnState) -> None:
        if not state.interrupt_sent and turn_obj is not None:
            state.interrupt_sent = True
            if not await self._safe_interrupt(turn_obj):
                state.cleanup_incomplete = True

    def _turn_submission(self, state: _CodexTurnState) -> CodeSubmission:
        self._submission.close()
        return self._submission if state.gate_opened else CodeSubmission()

    def _start_mcp_sync(self, server: Any, startup: _McpStartup) -> None:
        with self._mcp_stop_lock:
            if startup.cancel.is_set():
                return
            startup.begun.set()
        try:
            server.start()
        finally:
            try:
                with self._mcp_stop_lock:
                    if startup.cancel.is_set() and self._mcp_server is server:
                        if server.stop():
                            self._mcp_server = None
            except Exception as exc:
                logger.warning("Codex MCP server stop() after start failed: %s", exc)
            finally:
                startup.done.set()

    def _stop_mcp_sync(self, server: Any, *, wait_s: float) -> None:
        with self._mcp_stop_lock:
            if self._mcp_server is not server:
                return
            if (startup := self._mcp_startup) is not None:
                startup.cancel.set()
            running = startup is not None and startup.begun.is_set()
        if running and startup is not None and not startup.done.wait(timeout=wait_s):
            raise TimeoutError(
                f"Codex MCP server start() still running after {wait_s:.1f}s"
            )
        with self._mcp_stop_lock:
            if self._mcp_server is server:
                if not server.stop():
                    raise TimeoutError("Codex MCP server thread did not exit")
                self._mcp_server = None
            if self._mcp_server is None and self._mcp_startup is startup:
                self._mcp_startup = None

    async def _teardown_runtime_async(
        self, *, timeout_s: float | None = None, raise_errors: bool = False
    ) -> bool:
        effective = _CLEANUP_TIMEOUT_S if timeout_s is None else max(0.01, timeout_s)
        first_error: Exception | None = None
        incomplete = False
        cancelled: BaseException | None = None

        async def _run_step(label: str, coro: Any) -> bool:
            nonlocal first_error, incomplete
            try:
                if await _await_bounded(coro, timeout_s=effective):
                    return True
                msg = f"{label} timed out after {effective:.1f}s"
                logger.warning("%s", msg)
                first_error = first_error or TimeoutError(msg)
            except Exception as exc:
                logger.warning("%s failed: %s", label, exc)
                first_error = first_error or exc
            incomplete = True
            return False

        if (codex := self._codex) is not None:
            try:
                if await _run_step("Codex close()", codex.close()):
                    self._codex = None
            except asyncio.CancelledError as exc:
                cancelled, incomplete = exc, True
        if (server := self._mcp_server) is not None:
            try:
                await _run_step(
                    "Codex MCP server stop()",
                    asyncio.to_thread(self._stop_mcp_sync, server, wait_s=effective),
                )
            except asyncio.CancelledError as exc:
                cancelled, incomplete = cancelled or exc, True
        if cancelled is not None:
            raise cancelled
        if raise_errors and first_error is not None:
            raise first_error
        return not incomplete

    async def _ensure_runtime_async(
        self,
        cancel_event: asyncio.Event | None,
        deadline: float | None,
        loop: asyncio.AbstractEventLoop,
    ) -> Any:
        import openai_codex

        from rpent.planner.utils.http_mcp_server import HttpMcpServer

        _check_cancel_deadline(cancel_event, deadline, loop)
        if self._needs_reset:
            self._submission.close()
            if self._codex or self._mcp_server:
                rem = None if deadline is None else max(0.01, deadline - loop.time())
                budget = (
                    _CLEANUP_TIMEOUT_S if rem is None else min(_CLEANUP_TIMEOUT_S, rem)
                )
                try:
                    cleaned = await _await_with_cancel_and_deadline(
                        self._teardown_runtime_async(timeout_s=budget),
                        cancel_event,
                        deadline,
                        loop,
                    )
                except asyncio.TimeoutError:
                    cleaned = False
                if (
                    not cleaned
                    or self._codex is not None
                    or self._mcp_server is not None
                ):
                    raise _ResetCleanupError(
                        "Codex runtime reset failed: previous SDK or MCP server "
                        "did not shut down cleanly"
                    )
            self._submission = CodeSubmission()
            self._needs_reset = False

        if self._mcp_server is None:
            server = HttpMcpServer(_SubmissionBridgeToolkit(self._submission))
            startup = _McpStartup()
            self._mcp_server, self._mcp_startup = server, startup
            try:
                await _await_with_cancel_and_deadline(
                    asyncio.to_thread(self._start_mcp_sync, server, startup),
                    cancel_event,
                    deadline,
                    loop,
                )
            except BaseException:
                with self._mcp_stop_lock:
                    startup.cancel.set()
                self._needs_reset = True
                raise
            self._mcp_startup = None

        if self._codex is None:
            _check_cancel_deadline(cancel_event, deadline, loop)
            cfg = build_stateless_codex_config(
                mcp_url=self._mcp_server.url,
                base_url=self.base_url,
                api_key=self.api_key,
                cwd=self._resolve_cwd(),
                sandbox=self.sandbox,
                trace_root=self._trace_root,
            )
            self._codex = openai_codex.AsyncCodex(cfg)
        return self._codex

    async def aclose(self) -> None:
        with self._turn_lock:
            self._closed = True
        self.cancel()
        first_error: Exception | None = None
        try:
            if self._codex is not None or self._mcp_server is not None:
                await self._teardown_runtime_async(raise_errors=True)
        except Exception as exc:
            first_error = exc
        finally:
            capture_state, self._capture_state = self._capture_state, None
            trace_root, self._trace_root = self._trace_root, None
            if capture_state is not None and trace_root is not None:
                try:
                    from rpent.session.codex_capture import finalize_codex_capture

                    finalize_codex_capture(capture_state, trace_root)
                except Exception as exc:
                    logger.warning(
                        "Codex trace capture finalization failed: %s", exc
                    )
            temp_dir, self._temp_dir = self._temp_dir, None
            if temp_dir is not None:
                try:
                    temp_dir.cleanup()
                except Exception as exc:
                    first_error = first_error or exc
        if first_error is not None:
            raise first_error

    async def submit_turn(
        self,
        *,
        turn: int,
        next_cell_index: int,
        system_prompt: str,
        static_user_text: str,
        dynamic_user_text: str,
        images: Sequence[TurnImage],
        timeout_s: float | None = None,
        operator_tools: Sequence[Any] = (),
        execute_operator_tool: Any = None,
    ) -> BackendTurnResult:
        del execute_operator_tool
        if operator_tools:
            names = ", ".join(
                str(getattr(tool_item, "name", tool_item))
                for tool_item in operator_tools
            )
            raise ValueError(
                f"Stateless Codex planner does not support operator tools ({names}); "
                "use --planner api instead."
            )
        eff_timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        if not math.isfinite(eff_timeout) or eff_timeout <= 0:
            raise ValueError("timeout_s must be finite and positive")
        with self._turn_lock:
            if self._closed or self._cancelled:
                return BackendTurnResult(
                    code=None, status="cancelled", error="cancelled", elapsed_s=0.0
                )
        loop = asyncio.get_running_loop()
        cancel_event = asyncio.Event()
        with self._turn_lock:
            self._active_loop = loop
            self._cancel_event = cancel_event
            if self._cancelled or self._closed:
                cancel_event.set()
        try:
            user_text = static_user_text + dynamic_user_text
            return await self._submit_turn_async(
                turn=turn,
                next_cell_index=next_cell_index,
                system_prompt=system_prompt,
                user_text=user_text,
                images=images,
                timeout_s=eff_timeout,
                cancel_event=cancel_event,
                loop=loop,
            )
        finally:
            self._submission.close()
            with self._turn_lock:
                self._cancel_event = None
                self._active_loop = None

    async def _drain_cancelled_stream(
        self,
        stream_iter: Any,
        pending: asyncio.Task[Any] | None,
        active_turn: Any,
        state: _CodexTurnState,
        deadline: float,
        loop: asyncio.AbstractEventLoop,
    ) -> asyncio.Task[Any] | None:
        await self._interrupt_once(active_turn, state)
        drain_end = min(deadline, loop.time() + min(1.0, _CLEANUP_TIMEOUT_S))
        while not state.turn_finished and (rem := drain_end - loop.time()) > 0:
            pending = pending or asyncio.create_task(stream_iter.__anext__())
            if await _wait_task_or_cancel(pending, None, rem) != "done":
                break
            task, pending = pending, None
            try:
                event = task.result()
            except (StopAsyncIteration, Exception):
                break
            method = str(get_field(event, "method", ""))
            payload = get_field(event, "payload")
            if method == "thread/tokenUsage/updated":
                state._update_usage(
                    get_field(payload, "token_usage")
                    or get_field(payload, "tokenUsage")
                )
            elif method == "turn/completed":
                state._apply_turn_completed(payload, capture_error=False)
        if not state.turn_finished:
            self._needs_reset = True
        return pending

    def _handle_completed_item(self, item: Any, state: _CodexTurnState) -> str | None:
        item = unwrap(item)
        item_type = str(get_field(item, "type", ""))
        if item_type == "agentMessage":
            if text := str(get_field(item, "text", "")).strip():
                state.agent_texts.append(text)
        elif item_type == "reasoning":
            item_id = get_field(item, "id")
            summary, content = (
                jsonable(get_field(item, "summary")),
                jsonable(get_field(item, "content")),
            )
            delta_text = "".join(
                state.reasoning_deltas.pop(str(item_id), ())
                if item_id is not None
                else ()
            ).strip()
            text = _extract_text(summary) or _extract_text(content) or delta_text
            entry = {
                k: v
                for k, v in (
                    ("id", None if item_id is None else str(item_id)),
                    ("text", text),
                    ("summary", summary),
                    ("content", content),
                )
                if v
            }
            if entry:
                state.reasoning_items.append(entry)
        elif (
            item_type == "mcpToolCall"
            and not state.accepted_confirmed
            and str(get_field(item, "server", "")) == "rpent"
            and str(get_field(item, "tool", "")) == PYTHON_TOOL_NAME
            and status_field(item) == "completed"
            and not get_field(item, "error")
            and self._submission.accepted is not None
            and self._submission.value is not None
            and json_object(jsonable(get_field(item, "arguments")))
            == self._submission.value
        ):
            state.accepted_confirmed = True
            state.accepted_tool_call_id = str(get_field(item, "id", "")) or None
            return "interrupt"
        return None

    async def _handle_stream_error(
        self, payload: Any, turn: int, active_turn: Any, state: _CodexTurnState
    ) -> bool:
        summary = json.dumps(jsonable(payload), ensure_ascii=False, default=str)[:500]
        if not bool(get_field(payload, "will_retry", False)):
            state.stream_error, state.stream_error_payload = summary, payload
            logger.warning("Codex turn %d stream error: %s", turn, summary)
            return False
        state.retry_count += 1
        state.last_retry_error = summary
        logger.warning(
            "Codex turn %d retrying (%d): %s", turn, state.retry_count, summary
        )
        if (
            not state.accepted_confirmed
            and self._submission.accepted is None
            and classify_codex_error(payload)[1]
        ):
            self._submission.close()
            if self._submission.accepted is None:
                state.capacity_fast_aborted = True
            self._needs_reset = True
            logger.warning("Codex turn %d aborting immediately on capacity retry", turn)
            await self._interrupt_once(active_turn, state)
            return True
        return False

    async def _dispatch_stream_event(
        self, event: Any, turn: int, active_turn: Any, state: _CodexTurnState
    ) -> str | None:
        method, payload = (
            str(get_field(event, "method", "")),
            get_field(event, "payload"),
        )
        if method == "thread/tokenUsage/updated":
            state._update_usage(
                get_field(payload, "token_usage") or get_field(payload, "tokenUsage")
            )
        elif method in {"item/reasoning/summaryTextDelta", "item/reasoning/textDelta"}:
            delta = get_field(payload, "delta")
            if isinstance(delta, str) and delta:
                key = str(
                    get_field(payload, "item_id")
                    or get_field(payload, "itemId")
                    or "_default"
                )
                state.reasoning_deltas.setdefault(key, []).append(delta)
        elif method == "item/completed":
            return self._handle_completed_item(get_field(payload, "item"), state)
        elif method in {"error", "fatal"}:
            if await self._handle_stream_error(payload, turn, active_turn, state):
                return "break"
        elif method == "turn/completed":
            state._apply_turn_completed(payload, capture_error=True)
            return "break"
        return None

    async def _read_turn_stream(
        self,
        turn: int,
        active_turn: Any,
        state: _CodexTurnState,
        cancel_event: asyncio.Event,
        deadline: float,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        stream_iter = aiter(active_turn.stream())
        pending_next: asyncio.Task[Any] | None = None
        post_int_deadline: float | None = None

        async def _interrupt_post_accept() -> None:
            nonlocal post_int_deadline
            if state.interrupted_after_accept:
                return
            await self._interrupt_once(active_turn, state)
            state.interrupted_after_accept = True
            post_int_deadline = min(deadline, loop.time() + _POST_INTERRUPT_TIMEOUT_S)

        try:
            while True:
                if cancel_event.is_set():
                    pending_next = await self._drain_cancelled_stream(
                        stream_iter, pending_next, active_turn, state, deadline, loop
                    )
                    break

                wait_deadline = (
                    post_int_deadline
                    if state.interrupted_after_accept and post_int_deadline is not None
                    else deadline
                )
                if (rem := wait_deadline - loop.time()) <= 0:
                    outcome = "timeout"
                else:
                    pending_next = pending_next or asyncio.create_task(
                        stream_iter.__anext__()
                    )
                    outcome = await _wait_task_or_cancel(
                        pending_next, cancel_event, rem
                    )

                if outcome == "cancelled":
                    continue
                if outcome == "timeout":
                    state.timed_out = self._needs_reset = True
                    if not state.interrupted_after_accept:
                        await self._interrupt_once(active_turn, state)
                    break

                assert pending_next is not None
                task, pending_next = pending_next, None
                try:
                    event = task.result()
                except StopAsyncIteration:
                    break

                action = await self._dispatch_stream_event(
                    event, turn, active_turn, state
                )
                if action == "break":
                    break
                if action == "interrupt":
                    await _interrupt_post_accept()
        finally:
            pending_finished = True
            if pending_next is not None:
                pending_finished = await _cancel_and_reap(
                    pending_next, _STREAM_CLEANUP_GRACE_S
                )
                if not pending_finished:
                    self._needs_reset = True
                    logger.warning(
                        "Codex turn %d stream __anext__() did not finish within "
                        "%.1fs; skipping stream_iter.aclose() and resetting runtime",
                        turn,
                        _STREAM_CLEANUP_GRACE_S,
                    )
            aclose = getattr(stream_iter, "aclose", None)
            if pending_finished and callable(aclose):
                try:
                    if not await _await_bounded(
                        aclose(), timeout_s=_STREAM_CLEANUP_GRACE_S
                    ):
                        self._needs_reset = True
                except RuntimeError as exc:
                    self._needs_reset = True
                    logger.warning(
                        "Codex turn %d stream_iter.aclose() failed: %s", turn, exc
                    )

    def _build_turn_input(
        self, user_text: str, images: Sequence[TurnImage]
    ) -> list[dict[str, Any]]:
        turn_input: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
        if self.no_images:
            return turn_input
        for img in images:
            if img.label:
                turn_input.append({"type": "text", "text": f"[{img.label}]"})
            b64 = base64.b64encode(img.data).decode("ascii")
            turn_input.append(
                {
                    "type": "image",
                    "url": f"data:{img.media_type};base64,{b64}",
                }
            )
        return turn_input

    async def _submit_turn_async(
        self,
        *,
        turn: int,
        next_cell_index: int,
        system_prompt: str,
        user_text: str,
        images: Sequence[TurnImage],
        timeout_s: float,
        cancel_event: asyncio.Event,
        loop: asyncio.AbstractEventLoop,
    ) -> BackendTurnResult:
        import openai_codex
        from openai_codex.generated.v2_all import ReasoningEffort

        from rpent.planner._codex_shared import _SANDBOX_MODES

        started = time.monotonic()
        deadline = loop.time() + timeout_s
        state = _CodexTurnState()
        active_turn: Any = None

        try:
            codex = await self._ensure_runtime_async(cancel_event, deadline, loop)
            self._submission.begin(turn=turn, next_cell_index=next_cell_index)
            state.gate_opened = True

            thread_kwargs: dict[str, Any] = {
                "approval_mode": openai_codex.ApprovalMode.deny_all,
                "cwd": self._resolve_cwd(),
                "model": self.model,
                "sandbox": _SANDBOX_MODES[self.sandbox],
                "ephemeral": True,
                "base_instructions": system_prompt or None,
            }
            if self.service_tier:
                thread_kwargs["service_tier"] = self.service_tier
            thread = await _await_with_cancel_and_deadline(
                codex.thread_start(**thread_kwargs), cancel_event, deadline, loop
            )
            state.thread_id = str(get_field(thread, "id", "") or "") or None

            turn_kwargs: dict[str, Any] = {
                "model": self.model,
                "cwd": self._resolve_cwd(),
                "sandbox": _SANDBOX_MODES[self.sandbox],
                "approval_mode": openai_codex.ApprovalMode.deny_all,
                "effort": getattr(ReasoningEffort, self.reasoning_effort),
            }
            if self.service_tier:
                turn_kwargs["service_tier"] = self.service_tier
            turn_input = self._build_turn_input(user_text, images)
            active_turn = await _await_with_cancel_and_deadline(
                thread.turn(turn_input, **turn_kwargs),
                cancel_event,
                deadline,
                loop,
            )
            state.turn_id = str(get_field(active_turn, "id", "") or "") or None

            await self._read_turn_stream(
                turn, active_turn, state, cancel_event, deadline, loop
            )
        except (_TurnCancelledError, asyncio.CancelledError):
            self._needs_reset = True
            return state._build_result(
                self._turn_submission(state),
                round(time.monotonic() - started, 4),
                status="cancelled",
                error="cancelled",
            )
        except _ResetCleanupError as exc:
            return state._build_result(
                self._turn_submission(state),
                round(time.monotonic() - started, 4),
                status="error",
                error=str(exc),
                retryable=False,
            )
        except (asyncio.TimeoutError, TimeoutError):
            self._needs_reset = True
            return state._build_result(
                self._turn_submission(state),
                round(time.monotonic() - started, 4),
                status="error",
                error=f"TimeoutError: Codex turn timed out after {timeout_s:g}s",
                retryable=True,
            )
        except Exception as exc:
            self._needs_reset = True
            kind, cap = classify_codex_error(exc)
            return state._build_result(
                self._turn_submission(state),
                round(time.monotonic() - started, 4),
                status="error",
                error=f"{type(exc).__name__}: {exc}",
                retryable=(kind == "transient" or cap),
                is_capacity=cap,
            )

        elapsed_s = round(time.monotonic() - started, 4)
        sub = self._turn_submission(state)
        accepted, code = _accepted_snapshot(sub)

        if state.capacity_fast_aborted:
            return state._build_result(
                sub,
                elapsed_s,
                status="error",
                error=state.last_retry_error or "Codex capacity limit",
                retryable=True,
                is_capacity=True,
                extra_meta={"retry_kind": "capacity_fast_retry"},
            )

        if cancel_event.is_set():
            return state._build_result(
                sub,
                elapsed_s,
                status="cancelled",
                error="cancelled",
            )

        if accepted is not None and code is not None:
            return state._build_result(
                sub,
                elapsed_s,
                code=code,
                accepted_cell=accepted,
                tool_call_id=state.accepted_tool_call_id,
                status="completed",
                include_assistant_text=True,
            )

        if state.timed_out:
            return state._build_result(
                sub,
                elapsed_s,
                status="error",
                error=f"TimeoutError: Codex turn timed out after {timeout_s:g}s",
                retryable=True,
            )

        turn_error = state.turn_failed_msg or state.stream_error
        if turn_error is not None:
            retryable, is_cap, extra_meta = _classify_turn_failure(state, turn_error)
            return state._build_result(
                sub,
                elapsed_s,
                status="error",
                error=turn_error,
                retryable=retryable,
                is_capacity=is_cap,
                extra_meta=extra_meta,
            )

        if not state.turn_finished:
            self._needs_reset = True
            return state._build_result(
                sub,
                elapsed_s,
                status="error",
                error="Codex turn stream ended before turn/completed",
                retryable=True,
            )

        if state.terminal_status not in {None, "", "completed", "interrupted"}:
            return state._build_result(
                sub,
                elapsed_s,
                status="error",
                error=f"Codex turn ended with unexpected status: {state.terminal_status}",
                retryable=False,
            )

        return state._build_result(
            sub,
            elapsed_s,
            status="no_code",
            include_assistant_text=True,
        )
