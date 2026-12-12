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

"""Stateless Codex planner driver over ephemeral threads and direct MCP."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import openai_codex

from rpent.dashboard.events import UsageEvent
from rpent.planner.base import PlannerResult, cancel_and_wait, strip_mcp_prefix
from rpent.planner.codex import _Recorder, _status, build_codex_config
from rpent.planner.stateless.history import HistoryStore
from rpent.planner.stateless.observation import ObservationCollector
from rpent.planner.stateless.policy_tools import (
    StatelessCodePolicyTools,
    reject_stateless_codex_operator_tools,
)
from rpent.planner.stop import normalize_stop_info
from rpent.planner.utils.agent_runtime import AgentArtifacts, write_jsonl
from rpent.planner.utils.http_mcp_server import HttpMcpServer
from rpent.planner.utils.sdk import get_field, int_field, jsonable, unwrap
from rpent.tools.toolkit import Toolkit
from rpent.utils.logging import get_logger

logger = get_logger("stateless.codex_driver")

_INTERRUPT_TIMEOUT_S = 15.0
_RETRY_BACKOFFS_S: tuple[float, ...] = (0.5, 1.0)
_DEFAULT_CODE_TIMEOUT_S = 120.0
_DEFAULT_MAX_NO_CODE_RETRIES = 3
_USAGE_KEYS = (
    "total_input_tokens",
    "total_cached_input_tokens",
    "total_output_tokens",
    "total_reasoning_output_tokens",
)
_DISABLED_FEATURES: tuple[str, ...] = (
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "multi_agent",
    "hooks",
    "browser_use",
    "computer_use",
    "image_generation",
    "code_mode",
    "skill_search",
    "view_image",
)
_STATELESS_OVERRIDES: tuple[str, ...] = (
    *(f"features.{feature}=false" for feature in _DISABLED_FEATURES),
    "features.skip_host_skill_discovery=true",
    "features.code_mode_host=true",
    "memories.use_memories=false",
    "memories.generate_memories=false",
    'developer_instructions=""',
    'web_search="disabled"',
)


def _disabled_host_skills_override(cwd: str) -> str | None:
    """Build a ``skills.config=[...]`` override disabling host ``SKILL.md`` files."""
    codex_home = Path(
        os.environ.get("CODEX_HOME") or (Path.home() / ".codex")
    ).expanduser()
    roots = (
        codex_home / "skills",
        Path.home() / ".agents" / "skills",
        Path(cwd) / ".agents" / "skills",
    )
    seen: set[Path] = set()
    visited: set[Path] = set()
    for root in roots:
        try:
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
                current = Path(dirpath).resolve()
                if current in visited:
                    dirnames[:] = []
                    continue
                visited.add(current)
                # Symlinked skill trees can point back at an ancestor; descend
                # into each real directory once.
                dirnames[:] = [
                    name
                    for name in dirnames
                    if (current / name).resolve() not in visited
                ]
                if "SKILL.md" not in filenames:
                    continue
                resolved = (current / "SKILL.md").resolve()
                if resolved.is_file():
                    seen.add(resolved)
        except OSError:
            continue
    if not seen:
        return None
    entries = [
        f"{{ path = {json.dumps(str(path), ensure_ascii=False)}, enabled = false }}"
        for path in sorted(seen)
    ]
    return f"skills.config=[{', '.join(entries)}]"


def build_stateless_codex_config(
    *,
    mcp_url: str,
    base_url: str | None,
    api_key: str | None,
    cwd: str,
    sandbox: str = "full-access",
    trace_root: Path | None = None,
    code_timeout_s: float = _DEFAULT_CODE_TIMEOUT_S,
) -> Any:
    """Build an isolated ``openai_codex.CodexConfig`` for stateless turns.

    Args:
        mcp_url: URL of the in-process RPent MCP server.
        base_url: Custom Responses-compatible endpoint, or ``None``.
        api_key: API key exported to the Codex child process, or ``None``.
        cwd: Working directory passed to the Codex child process.
        sandbox: Sandbox mode name for the Codex child process.
        trace_root: Optional directory for native Codex rollout traces.
        code_timeout_s: Per-cell Python execution timeout in seconds.

    Returns:
        Configured ``openai_codex.CodexConfig`` restricted to RPent's MCP server.
    """
    base_cfg = build_codex_config(
        mcp_url=mcp_url,
        base_url=base_url,
        api_key=api_key,
        cwd=cwd,
        sandbox=sandbox,
        trace_root=trace_root,
    )
    tool_timeout_sec = max(int(code_timeout_s) + 60, 180)
    skills_override = _disabled_host_skills_override(cwd)
    existing = tuple(
        item
        for item in (base_cfg.config_overrides or ())
        if skills_override is None or not item.startswith("skills.config=")
    )
    extra: list[str] = [
        *_STATELESS_OVERRIDES,
        f"mcp_servers.rpent.tool_timeout_sec={tool_timeout_sec}",
        'mcp_servers.rpent.enabled_tools=["python"]',
        "mcp_servers.rpent.required=true",
        'mcp_servers.rpent.default_tools_approval_mode="approve"',
    ]
    if skills_override is not None:
        extra.append(skills_override)
    return replace(base_cfg, config_overrides=(*existing, *extra))


@dataclass
class _StatelessRecorder(_Recorder):
    """Extend ``_Recorder`` to accumulate usage across fresh ephemeral threads."""

    _turn_usage: tuple[int, int, int, int] = (0, 0, 0, 0)
    _turn_messages: list[str] = field(default_factory=list)

    def begin_turn(self) -> None:
        """Reset per-thread usage high-water mark and assistant text buffer."""
        self._turn_usage = (0, 0, 0, 0)
        self._turn_messages.clear()
        self.error = None

    @property
    def turn_assistant_text(self) -> str:
        """Return concatenated assistant text produced during the current turn."""
        return "\n".join(self._turn_messages).strip()

    def _render_item(self, item: Any) -> str:
        unwrapped = unwrap(item)
        if str(get_field(unwrapped, "type", "")) == "agentMessage":
            text = str(get_field(unwrapped, "text", "")).strip()
            if text:
                self._turn_messages.append(text)
        return super()._render_item(item)

    def _set_usage(self, usage: Any) -> bool:
        if usage is None:
            return False
        total = get_field(usage, "total", usage)
        current = (
            int_field(total, "input_tokens"),
            int_field(total, "cached_input_tokens"),
            int_field(total, "output_tokens"),
            int_field(total, "reasoning_output_tokens"),
        )
        deltas = tuple(
            max(0, new - old)
            for new, old in zip(current, self._turn_usage, strict=True)
        )
        if not any(deltas):
            return False
        self._turn_usage = tuple(
            max(new, old) for new, old in zip(current, self._turn_usage, strict=True)
        )
        for key, delta in zip(_USAGE_KEYS, deltas, strict=True):
            self.usage[key] += delta
        self.usage_observed = True
        self.turns += 1
        self.dashboard_events.emit(
            UsageEvent(
                inp=self.usage["total_input_tokens"],
                out=self.usage["total_output_tokens"],
                tool_calls=self.tool_calls,
            )
        )
        return True


def _is_python_mcp_call(item: Any) -> bool:
    unwrapped = unwrap(item)
    return (
        str(get_field(unwrapped, "type", "")) == "mcpToolCall"
        and strip_mcp_prefix(str(get_field(unwrapped, "tool", ""))) == "python"
    )


def _is_transient_error(exc: BaseException) -> bool:
    return isinstance(
        exc,
        (
            openai_codex.TransportClosedError,
            ConnectionError,
            BrokenPipeError,
            EOFError,
        ),
    ) or openai_codex.is_retryable_error(exc)


async def _close_codex(codex: Any | None) -> None:
    if codex is not None:
        with contextlib.suppress(Exception):
            await codex.close()


async def _execute_ephemeral_turn(
    *,
    codex: Any,
    system_prompt: str,
    turn_inputs: list[Any],
    thread_options: dict[str, Any],
    turn_options: dict[str, Any],
    recorder: _StatelessRecorder,
    output_file: Any,
    raw_file: Any,
) -> str | None:
    """Run one ephemeral Codex thread and interrupt once ``python`` completes."""
    thread = await codex.thread_start(
        ephemeral=True,
        base_instructions=system_prompt,
        developer_instructions="",
        **thread_options,
    )
    turn_handle = await thread.turn(turn_inputs, **turn_options)
    interrupt_requested = False
    async for event in turn_handle.stream():
        method = str(get_field(event, "method", ""))
        payload = get_field(event, "payload")
        write_jsonl(raw_file, {"method": method, "payload": jsonable(payload)})
        if rendered := recorder.observe(event):
            output_file.write(rendered)
            output_file.flush()
        if method == "item/completed" and not interrupt_requested:
            if _is_python_mcp_call(get_field(payload, "item")):
                interrupt_requested = True
                try:
                    await asyncio.wait_for(
                        turn_handle.interrupt(), timeout=_INTERRUPT_TIMEOUT_S
                    )
                except openai_codex.JsonRpcError as exc:
                    if "no active turn" not in str(exc.message).lower():
                        raise
                except asyncio.TimeoutError:
                    # The cell already ran; keep draining so the run deadline,
                    # not the interrupt acknowledgement, decides the outcome.
                    logger.warning(
                        "Codex stateless interrupt was not acknowledged within %.0fs",
                        _INTERRUPT_TIMEOUT_S,
                    )
        if method == "turn/completed":
            terminal = get_field(payload, "turn")
            status = _status(terminal)
            detail = get_field(terminal, "error")
            if detail and not (status == "interrupted" and interrupt_requested):
                return str(get_field(detail, "message", detail))
            if status == "failed":
                return recorder.error or "Codex turn failed"
            return None
    raise openai_codex.TransportClosedError(
        "Codex turn stream ended without turn/completed"
    )


async def run_stateless_codex(
    *,
    system_prompt: str,
    user_message: str,
    toolkit: Toolkit,
    max_turns: int,
    output_dir: str | Path,
    dashboard_events: Any,
    thread_options: dict[str, Any],
    turn_options: dict[str, Any],
    base_url: str | None = None,
    api_key: str | None = None,
    cwd: str | None = None,
    sandbox: str = "full-access",
    timeout_s: float = 600.0,
    context_window: int | None = None,
    no_images: bool = False,
    output_path: Path | None = None,
    trace_root: Path | None = None,
    max_no_code_retries: int = _DEFAULT_MAX_NO_CODE_RETRIES,
) -> PlannerResult:
    """Run a stateless multi-turn Codex loop mounting ``StatelessCodePolicyTools``.

    Each turn collects a fresh observation snapshot, renders a deterministic
    history-first prompt, starts an ephemeral Codex thread, and interrupts the
    turn as soon as the single ``python`` MCP tool call completes.
    """
    if not isinstance(toolkit, StatelessCodePolicyTools):
        raise TypeError(
            "run_stateless_codex requires a StatelessCodePolicyTools toolkit"
        )
    reject_stateless_codex_operator_tools(toolkit)
    policy_tools = toolkit
    toolkit.set_tool_budget(max_turns)
    artifacts = AgentArtifacts(
        "codex_stateless",
        output_path,
        directory=Path(output_dir) if output_path is None else None,
    )
    recorder = _StatelessRecorder(dashboard_events=dashboard_events)
    history = HistoryStore()
    collector = ObservationCollector(policy_tools, no_images=no_images)
    server = HttpMcpServer(policy_tools)

    codex: Any | None = None
    no_code_retries = 0
    error: str | None = None
    stop_reason: str | None = None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s

    policy_tools.set_cell_callback(history.append_cell)
    if context_window is None:
        # Warn once, outside the turn loop: every turn would repeat it.
        logger.warning(
            "Codex stateless runs without --context-window send the full "
            "history on every turn; pass --context-window to bound the prompt"
        )
    try:
        mcp_url = await asyncio.to_thread(server.start)
        config = build_stateless_codex_config(
            mcp_url=mcp_url,
            base_url=base_url,
            api_key=api_key,
            cwd=cwd or str(Path(output_dir)),
            sandbox=sandbox,
            trace_root=trace_root,
            code_timeout_s=policy_tools.timeout_s,
        )
        with (
            artifacts.output_path.open("w") as output_file,
            artifacts.raw_stream_path.open("w") as raw_file,
        ):
            for turn in range(1, max_turns + 1):
                if loop.time() >= deadline:
                    stop_reason = "timeout"
                    error = f"Codex stateless timed out after {timeout_s}s"
                    break
                # An external robot stop is sticky until a caller resumes it;
                # the api loop resumes at every run start, and a stateless turn
                # boundary is the only place this driver can do the same.
                # Draining waits for robot calls the abandoned turn may still
                # hold, so it runs off this loop and gives up at the run
                # deadline inside its worker; a failed cancellation must not
                # escape without a result.
                try:
                    await asyncio.to_thread(
                        policy_tools.resume_calls, max(0.0, deadline - loop.time())
                    )
                except TimeoutError:
                    stop_reason = "timeout"
                    error = f"Codex stateless timed out after {timeout_s}s"
                    break
                except Exception as exc:
                    stop_reason = "planner_error"
                    error = f"{type(exc).__name__}: {exc}"
                    break
                policy_tools.begin_turn(turn)
                snapshot = await asyncio.to_thread(collector.collect)
                prompt_text = history.render_history_first_prompt(
                    task_prompt=user_message,
                    observation_summary=snapshot.summary,
                    current_turn=turn,
                    context_window=context_window,
                    image_count=len(snapshot.images),
                )
                turn_inputs: list[Any] = [
                    openai_codex.TextInput(text=prompt_text),
                    *(
                        openai_codex.ImageInput(
                            url=(
                                f"data:{img.media_type};base64,"
                                f"{base64.b64encode(img.image_bytes).decode('ascii')}"
                            )
                        )
                        for img in snapshot.images
                    ),
                ]

                turn_error: str | None = None
                for attempt in range(len(_RETRY_BACKOFFS_S) + 1):
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        stop_reason = "timeout"
                        error = f"Codex stateless timed out after {timeout_s}s"
                        break
                    recorder.begin_turn()
                    if codex is None:
                        codex = openai_codex.AsyncCodex(config)
                    try:
                        turn_error = await asyncio.wait_for(
                            _execute_ephemeral_turn(
                                codex=codex,
                                system_prompt=system_prompt,
                                turn_inputs=turn_inputs,
                                thread_options=thread_options,
                                turn_options=turn_options,
                                recorder=recorder,
                                output_file=output_file,
                                raw_file=raw_file,
                            ),
                            timeout=remaining,
                        )
                        break
                    except asyncio.TimeoutError:
                        await _close_codex(codex)
                        codex = None
                        if policy_tools.finish_result is not None:
                            logger.warning(
                                "Codex stateless turn %d timed out after finish",
                                turn,
                            )
                            stop_reason = "completed"
                            break
                        stop_reason = "timeout"
                        error = f"Codex stateless timed out after {timeout_s}s"
                        break
                    except Exception as exc:
                        await _close_codex(codex)
                        codex = None
                        if policy_tools.finish_result is not None:
                            logger.warning(
                                "Codex stateless turn %d ended after finish (%s)",
                                turn,
                                exc,
                            )
                            stop_reason = "completed"
                            break
                        if policy_tools.cells_in_turn > 0:
                            # The cell already ran, so this turn is complete;
                            # the next turn re-observes and carries its history.
                            logger.warning(
                                "Codex stateless turn %d stream ended after the "
                                "cell (%s); continuing with the next turn",
                                turn,
                                exc,
                            )
                            break
                        if _is_transient_error(exc) and attempt < len(
                            _RETRY_BACKOFFS_S
                        ):
                            backoff = _RETRY_BACKOFFS_S[attempt]
                            logger.warning(
                                "Codex stateless turn %d transient error (%s); "
                                "retrying in %.1fs",
                                turn,
                                exc,
                                backoff,
                            )
                            await asyncio.sleep(backoff)
                            continue
                        stop_reason = "planner_error"
                        error = f"{type(exc).__name__}: {exc}"
                        break

                if stop_reason is not None:
                    break
                if policy_tools.finish_result is not None:
                    stop_reason = "completed"
                    break
                if turn_error is not None:
                    if policy_tools.cells_in_turn == 0:
                        stop_reason = "planner_error"
                        error = turn_error
                        break
                    # The cell already ran, so this turn is complete; the next
                    # turn re-observes and carries its history.
                    logger.warning(
                        "Codex stateless turn %d reported an error after the "
                        "cell (%s); continuing with the next turn",
                        turn,
                        turn_error,
                    )
                if policy_tools.cells_in_turn == 0:
                    note = recorder.turn_assistant_text or "(no python cell executed)"
                    history.append_note(turn, note)
                    no_code_retries += 1
                    if no_code_retries > max_no_code_retries:
                        stop_reason = "no_code_budget"
                        break
                else:
                    no_code_retries = 0
            else:
                stop_reason = "budget"

            if error:
                output_file.write(f"\n[{artifacts.backend}] {error}\n")
                write_jsonl(raw_file, {"type": "error", "message": error})
    finally:
        await _close_codex(codex)
        # Every exit above can leave a python call admitted on the server
        # thread. Cancelling drains it before the server stops, and a failed
        # cancellation must not replace the result the caller is waiting for.
        try:
            await cancel_and_wait(policy_tools.cancel_active_and_wait)
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            logger.warning("Codex stateless cleanup failed: %s", message)
            error = message if error is None else f"{error}; {message}"
        policy_tools.set_cell_callback(None)
        with contextlib.suppress(Exception):
            await asyncio.to_thread(server.stop)

    if policy_tools.finish_result is not None and stop_reason != "completed":
        # A cell that finished while the run was being torn down ends the
        # task, so the timeout or failure that stopped the loop no longer
        # applies.
        logger.warning("Codex stateless finished while draining after %s", stop_reason)
        stop_reason = "completed"
        error = None

    last_message_path = artifacts.sidecar(".last")
    if recorder.final_response is not None:
        last_message_path.write_text(recorder.final_response)
    stats: dict[str, Any] = {
        **recorder.stats(),
        "turns_used": policy_tools.tool_calls_used,
    }
    stop_info = (
        normalize_stop_info(None, reason="no_code_budget")
        if stop_reason == "no_code_budget"
        else None
    )
    return artifacts.result(
        finish_result=policy_tools.finish_result,
        final_response=recorder.final_response,
        stats=stats,
        stop_reason=stop_reason,
        error=error,
        last_message_path=last_message_path,
        stop_info=stop_info,
    )
