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

"""Codex SDK configuration, sessions, and event conversion.

RPent tools are exposed through the shared HTTP MCP server. The agent runtime
owns session cleanup, artifact bookkeeping, and queued interaction; this
adapter owns Codex SDK sessions and event conversion.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import queue
from pathlib import Path
from typing import Any
from uuid import uuid4

import openai_codex
from openai_codex.generated.v2_all import ReasoningEffort

from rpent.dashboard.events import DashboardEventSink
from rpent.dashboard.interaction import DashboardInteractionPort, DashboardMessage
from rpent.dashboard.planner_control import PlannerInteractionControl
from rpent.planner._codex_shared import (
    PROVIDER_ENV_KEY,
    PROVIDER_ID,
    _codex_mcp_config_overrides,
    _extract_text,
    _is_tool_item,
    _payload_size,
    _Recorder,
    _status,
    _summarise_item,
    build_codex_config,
)
from rpent.planner.base import (
    REASONING_EFFORTS,
    Planner,
    PlannerCancellation,
    PlannerResult,
    run_planner_loop,
)
from rpent.planner.utils.agent_runtime import AgentArtifacts
from rpent.planner.utils.agent_session import run_agent
from rpent.planner.utils.sdk import get_field, jsonable
from rpent.session.codex_capture import finalize_codex_capture
from rpent.tools.toolkit import Toolkit
from rpent.utils.config import get_repo_root

__all__ = [
    "PROVIDER_ENV_KEY",
    "PROVIDER_ID",
    "CodexPlanner",
    "_Recorder",
    "_codex_mcp_config_overrides",
    "_extract_text",
    "_is_tool_item",
    "_payload_size",
    "_status",
    "_summarise_item",
    "build_codex_config",
    "build_probe_config",
    "run_probe_turn",
]

_INTERRUPT_TIMEOUT_S = 15

# Sandbox applied to model-generated shell commands. ``full-access`` lets the
# planner reach the same services as its tools; ``read-only`` blocks shell
# network access, so an evaluation observes only tool-driven robot actions.
_SANDBOX_MODES = {
    "read-only": openai_codex.Sandbox.read_only,
    "workspace-write": openai_codex.Sandbox.workspace_write,
    "full-access": openai_codex.Sandbox.full_access,
}


# ---------------------------------------------------------------------------
# Public backend
# ---------------------------------------------------------------------------


class CodexPlanner(Planner):
    """Planner backed by the OpenAI Codex Python SDK."""

    def __init__(
        self,
        *,
        output_dir: str,
        dashboard_events: DashboardEventSink,
        repo_root: str | Path | None = None,
        timeout_s: float | None = None,
        extra_dirs: list[str] | None = None,
        output_path: str | Path | None = None,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        reasoning_effort: str | None = None,
        sandbox: str | None = None,
        stateless: bool = False,
        context_window: int | None = None,
        no_images: bool = False,
    ):
        """Initialize the Codex SDK backend."""
        self._output_dir = str(output_dir)
        self._explicit_repo_root = str(repo_root) if repo_root is not None else None
        self._repo_root = self._explicit_repo_root or str(get_repo_root())
        self._timeout_s = (
            timeout_s if stateless else (600 if timeout_s is None else timeout_s)
        )
        self._extra_dirs = extra_dirs or []
        self._output_path = Path(output_path) if output_path else None
        self._model = model or os.environ.get("CODEX_MODEL", None)
        self._base_url = base_url or os.environ.get("CODEX_BASE_URL", None)
        self._api_key = api_key or os.environ.get("CODEX_API_KEY", None)
        self._service_tier = os.environ.get("CODEX_SERVICE_TIER", None)
        self._dashboard_events = dashboard_events
        self._stateless = stateless
        if context_window is not None and (
            isinstance(context_window, bool)
            or not isinstance(context_window, int)
            or context_window < 1
        ):
            raise ValueError(
                f"context_window must be a positive integer, got {context_window!r}"
            )
        self._context_window = context_window
        self._no_images = no_images
        effective_sandbox = (
            ("read-only" if stateless else "full-access")
            if sandbox is None
            else sandbox
        )
        effective_reasoning_effort = (
            ("high" if stateless else "none")
            if reasoning_effort is None
            else reasoning_effort
        )
        if effective_reasoning_effort not in REASONING_EFFORTS:
            raise ValueError(
                f"unsupported reasoning effort: {effective_reasoning_effort}"
            )
        if effective_sandbox not in _SANDBOX_MODES:
            raise ValueError(f"unsupported sandbox: {effective_sandbox}")
        self._sandbox = effective_sandbox
        self._thread_options = {
            "approval_mode": openai_codex.ApprovalMode.deny_all,
            "cwd": self._repo_root,
            "model": self._model,
            "sandbox": _SANDBOX_MODES[effective_sandbox],
        }
        if self._service_tier:
            self._thread_options["service_tier"] = self._service_tier
        self._turn_options = {
            **self._thread_options,
            "effort": getattr(ReasoningEffort, effective_reasoning_effort),
        }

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
    ) -> PlannerResult:
        """Run one or more Codex SDK turns for the given prompt."""
        if input_queue is not None and dashboard_interaction is not None:
            raise ValueError(
                "input_queue and dashboard_interaction cannot be used together"
            )
        try:
            capture_state = toolkit.state
        except RuntimeError:
            capture_state = None
        trace_root = (
            capture_state.trajectory_dir / "codex" / uuid4().hex
            if capture_state is not None and capture_state.get_task() is not None
            else None
        )
        coro = (
            self._solve_stateless(
                system_prompt=system_prompt,
                user_message=user_message,
                toolkit=toolkit,
                max_turns=max_turns,
                dashboard_interaction=dashboard_interaction,
                input_queue=input_queue,
                trace_root=trace_root,
                cancellation=cancellation,
            )
            if self._stateless
            else self._solve(
                prompt=(
                    f"{system_prompt}\n\n{user_message}"
                    if system_prompt
                    else user_message
                ),
                toolkit=toolkit,
                max_turns=max_turns,
                interaction=dashboard_interaction,
                input_queue=input_queue,
                trace_root=trace_root,
            )
        )
        result = None
        try:
            result = run_planner_loop(coro, None if self._stateless else cancellation)
            return result
        finally:
            try:
                toolkit.set_tool_budget(None)
            except RuntimeError:
                pass
            if trace_root is not None and (
                not self._stateless
                or result is None
                or "codex_trace" not in result.stats
            ):
                capture_stats = finalize_codex_capture(capture_state, trace_root)
                if result is not None:
                    result.stats["codex_trace"] = {
                        "sdk_version": openai_codex.__version__,
                        **capture_stats,
                    }

    async def _solve_stateless(
        self,
        *,
        system_prompt: str,
        user_message: str,
        toolkit: Toolkit,
        max_turns: int,
        dashboard_interaction: DashboardInteractionPort | None = None,
        input_queue: queue.Queue[str | None] | None = None,
        trace_root: Path | None = None,
        cancellation: PlannerCancellation | None = None,
    ) -> PlannerResult:
        """Run one stateless Codex session with ephemeral threads per turn."""
        from rpent.planner.stateless.codex_driver import run_stateless_codex

        return await run_stateless_codex(
            system_prompt=system_prompt,
            user_message=user_message,
            toolkit=toolkit,
            max_turns=max_turns,
            output_dir=self._output_dir,
            dashboard_events=self._dashboard_events,
            thread_options=self._thread_options,
            turn_options=self._turn_options,
            base_url=self._base_url,
            api_key=self._api_key,
            cwd=self._explicit_repo_root,
            sandbox=self._sandbox,
            timeout_s=self._timeout_s,
            context_window=self._context_window,
            no_images=self._no_images,
            output_path=self._output_path,
            trace_root=trace_root,
            finalize_trace=True,
            dashboard_interaction=dashboard_interaction,
            input_queue=input_queue,
            cancellation=cancellation,
        )

    async def _solve(
        self,
        *,
        prompt: str,
        toolkit: Toolkit,
        max_turns: int,
        interaction: DashboardInteractionPort | None,
        input_queue: queue.Queue[str | None] | None,
        trace_root: Path | None = None,
    ) -> PlannerResult:
        """Run one SDK session, optionally accepting queued follow-up input."""
        artifacts = AgentArtifacts("codex_sdk", self._output_path)
        recorder = _Recorder(dashboard_events=self._dashboard_events)

        def create_session(url, control, emit):
            return _CodexSession(
                config=self._build_config(url, trace_root=trace_root),
                thread_options=self._thread_options,
                turn_options=self._turn_options,
                recorder=recorder,
                emit_event=lambda event: emit(_message_to_json(event)),
                control=control,
            )

        error, stop_reason, cleanup_complete = await run_agent(
            prompt=prompt,
            toolkit=toolkit,
            max_turns=max_turns,
            artifacts=artifacts,
            recorder=recorder,
            events=self._dashboard_events,
            create_session=create_session,
            timeout_s=self._timeout_s,
            label="Codex SDK",
            input_queue=input_queue,
            interaction=interaction,
        )
        last_message_path = artifacts.sidecar(".last")
        if recorder.final_response is not None:
            last_message_path.write_text(recorder.final_response)
        return artifacts.result(
            finish_result=recorder.finish_result,
            final_response=recorder.final_response,
            stats={**recorder.stats(), "turns_used": toolkit.tool_calls_used},
            stop_reason=stop_reason,
            error=error,
            cleanup_complete=cleanup_complete,
            last_message_path=last_message_path,
        )

    # -- config builder ----------------------------------------------------

    def _build_config(self, mcp_url: str, *, trace_root: Path | None = None) -> Any:
        return build_codex_config(
            mcp_url=mcp_url,
            base_url=self._base_url,
            api_key=self._api_key,
            cwd=self._repo_root,
            sandbox=self._sandbox,
            trace_root=trace_root,
        )


class _CodexSession:
    """Own one Codex thread and its current interruptible turn."""

    def __init__(
        self,
        *,
        config: Any,
        thread_options: dict[str, Any],
        turn_options: dict[str, Any],
        recorder: "_Recorder",
        emit_event,
        control: PlannerInteractionControl | None,
    ) -> None:
        self._config = config
        self._thread_options = thread_options
        self._turn_options = turn_options
        self._recorder = recorder
        self._emit_event = emit_event
        self._control = control
        self._codex: Any | None = None
        self._thread: Any | None = None
        self._turn: Any | None = None
        self._turn_done: asyncio.Event | None = None
        self._turn_task: asyncio.Task[Any] | None = None
        self._closing = False
        self.diagnostics: list[str] = []
        self.cleanup_complete: bool | None = None
        self.stop_reason: str | None = None
        self._interrupt_response: asyncio.Future[Exception | None] | None = None

    @property
    def error(self) -> str | None:
        return "; ".join(self.diagnostics) or None

    def _record_error(self, message: str) -> None:
        if message and message not in self.diagnostics:
            self.diagnostics.append(message)

    async def run(self, prompt: str) -> None:
        self._codex = openai_codex.AsyncCodex(self._config)
        self._thread = await self._codex.thread_start(**self._thread_options)
        await self._submit_text(prompt)
        if self._control is None:
            await asyncio.shield(self._turn_task)
        else:
            await self._control.start()
            await self._control.run(self)

    async def submit(self, message: DashboardMessage) -> int:
        """Start a queued turn in the same conversation."""
        return await self._submit_text(message.text)

    async def _submit_text(self, text: str) -> int:
        if self._closing or self._thread is None:
            raise RuntimeError("Codex conversation is closed")
        if self._turn is not None:
            raise RuntimeError("Cannot submit while a Codex turn is active")
        self._turn = await self._thread.turn(text, **self._turn_options)
        self._interrupt_response = None
        self.stop_reason = None
        self._turn_done = asyncio.Event()
        self._turn_task = asyncio.create_task(
            self._consume_turn(self._turn, self._turn_done)
        )
        return 1

    async def interrupt(self) -> int:
        turn = self._turn
        done = self._turn_done
        if turn is None or done is None:
            return 0
        await self._request_interrupt(turn)
        try:
            await asyncio.wait_for(done.wait(), timeout=_INTERRUPT_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise RuntimeError("Codex did not finish the interrupted turn") from None
        # ``_consume_turn`` reports the matching completed turn boundary.
        return 0

    async def _request_interrupt(self, turn: Any) -> None:
        response = self._interrupt_response
        if response is None:
            # The caller owns the RPC. Other waiters share only its outcome.
            response = self._interrupt_response = (
                asyncio.get_running_loop().create_future()
            )
            try:
                await asyncio.wait_for(turn.interrupt(), timeout=_INTERRUPT_TIMEOUT_S)
            except asyncio.CancelledError:
                response.set_result(RuntimeError("Codex interrupt request cancelled"))
                if self._interrupt_response is response:
                    self._interrupt_response = None
                raise
            except Exception as exc:
                response.set_result(exc)
            else:
                response.set_result(None)
        error = await asyncio.shield(response)
        if error is not None and not (
            isinstance(error, openai_codex.JsonRpcError)
            and error.message == "no active turn to interrupt"
        ):
            if self._interrupt_response is response:
                self._interrupt_response = None
            raise error

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        turn = self._turn
        done = self._turn_done
        if turn is not None and done is not None:
            try:
                await self._request_interrupt(turn)
            except Exception as exc:
                self.cleanup_complete = False
                self._record_error(
                    f"Codex interrupt failed: {str(exc) or type(exc).__name__}"
                )
            try:
                await asyncio.wait_for(done.wait(), timeout=_INTERRUPT_TIMEOUT_S)
            except asyncio.TimeoutError:
                if self._turn_task is not None:
                    self._turn_task.cancel()
                self.cleanup_complete = False
                self._record_error("Codex did not finish the interrupted turn")
        elif self._interrupt_response is not None:
            # A natural terminal can precede the caller's bounded RPC response.
            await asyncio.shield(self._interrupt_response)
        if self._turn_task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._turn_task
        if self._codex is not None:
            await self._codex.close()

    async def _consume_turn(self, turn: Any, done: asyncio.Event) -> None:
        try:
            async for event in turn.stream():
                self._emit_event(event)
                if self._recorder.error:
                    self._record_error(self._recorder.error)
                method = str(get_field(event, "method", ""))
                payload = get_field(event, "payload")

                if method != "turn/completed":
                    continue
                terminal = get_field(payload, "turn")
                status = _status(terminal)
                detail = get_field(terminal, "error")
                expected_interrupt = False
                response = self._interrupt_response
                if status == "interrupted" and response is not None:
                    # The terminal notification can arrive before the RPC response.
                    # Only an acknowledged local request explains this interruption.
                    error = await asyncio.shield(response)
                    expected_interrupt = error is None
                if detail:
                    message = str(get_field(detail, "message", detail))
                    if expected_interrupt:
                        self._recorder.interruption_diagnostics.append(message)
                    else:
                        self._record_error(message)
                if status == "failed" and not self.diagnostics:
                    self._record_error("Codex turn failed")
                self.stop_reason = status or None
                self._turn = None
                self._turn_done = None
                done.set()
                if self._closing:
                    return
                if self._control is None:
                    return
                if self.error is not None or self._recorder.finish_result is not None:
                    self._control.end()
                else:
                    await self._control.complete(self)
                return
            raise RuntimeError("Codex turn stream ended without turn/completed")
        except Exception as exc:
            self._turn = None
            self._turn_done = None
            done.set()
            self._record_error(f"{type(exc).__name__}: {exc}")
            if not self._closing and self._control is not None:
                self._control.end()


# ---------------------------------------------------------------------------
# Probe helpers
# ---------------------------------------------------------------------------


def run_probe_turn(
    config: Any,
    *,
    prompt: str,
    model: str | None,
    timeout_s: int,
    image_bytes: bytes | None = None,
    output_schema: dict[str, Any] | None = None,
) -> str:
    """Run one tool-free Codex turn and return its final assistant text.

    Connectivity checks and visual grounding use the same asynchronous SDK as
    task sessions. The synchronous boundary is retained for existing callers.
    SDK exceptions propagate unchanged so checks can classify them. The async
    session raises ``TimeoutError`` when the turn exceeds ``timeout_s``.

    Args:
        image_bytes: Optional PNG image supplied to a visual point selector.
        output_schema: Optional structured-output schema for the final response.
        config: Config from :func:`build_probe_config`.
        prompt: The probe prompt to send.
        model: Model id, or ``None`` to use the Codex-configured default.
        timeout_s: Wall-clock cap for the turn.

    Returns:
        The turn's final response text, empty if the model produced none.

    Raises:
        RuntimeError: If the turn reported ``failed`` or produced no result.
    """
    options: dict[str, Any] = {
        "approval_mode": openai_codex.ApprovalMode.deny_all,
        "sandbox": openai_codex.Sandbox.read_only,
    }
    if model:
        options["model"] = model
    if service_tier := os.environ.get("CODEX_SERVICE_TIER", None):
        options["service_tier"] = service_tier

    turn_input = prompt
    turn_options = dict(options)
    if image_bytes is not None:
        import base64

        turn_input = [
            openai_codex.TextInput(prompt),
            openai_codex.ImageInput(
                "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")
            ),
        ]
    if output_schema is not None:
        turn_options["output_schema"] = output_schema

    async def run():
        codex = openai_codex.AsyncCodex(config=config)
        turn = None

        async def request():
            nonlocal turn
            thread = await codex.thread_start(**options)
            turn = await thread.turn(turn_input, **turn_options)
            return await turn.run()

        try:
            return await asyncio.wait_for(request(), timeout=timeout_s)
        except asyncio.TimeoutError:
            if turn is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(turn.interrupt(), timeout=5)
            raise TimeoutError(
                f"the Codex SDK did not finish within {timeout_s}s."
            ) from None
        finally:
            await codex.close()

    result = asyncio.run(run())
    if result is None:
        raise RuntimeError("the Codex SDK returned no turn result")

    status = str(get_field(result, "status", "") or "")
    if status == "failed":
        error = get_field(result, "error")
        raise RuntimeError(f"Codex turn failed: {get_field(error, 'message', error)}")
    return str(get_field(result, "final_response", "") or "")


def build_probe_config(base_url: str | None = None) -> Any:
    """Build a Codex config for the connectivity probe.

    Identical to the planner's config except that no MCP server is attached,
    so the probe starts no in-process HTTP server and exposes no tools.

    Args:
        base_url: Endpoint override; falls back to ``CODEX_BASE_URL``.

    Returns:
        The ``openai_codex.CodexConfig`` for a tool-free probe session.
    """
    return build_codex_config(
        mcp_url=None,
        base_url=base_url or os.environ.get("CODEX_BASE_URL", None),
        api_key=os.environ.get("CODEX_API_KEY", None),
        cwd=str(get_repo_root()),
    )


# ---------------------------------------------------------------------------
# SDK utilities
# ---------------------------------------------------------------------------


def _message_to_json(message: Any) -> dict[str, Any]:
    return {
        "method": get_field(message, "method", ""),
        "payload": jsonable(get_field(message, "payload")),
    }
