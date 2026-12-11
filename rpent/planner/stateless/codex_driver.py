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
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]

import openai_codex

from rpent.code_policy.toolkit import CodePolicyTools
from rpent.dashboard.events import TranscriptEvent, UsageEvent
from rpent.planner._codex_shared import (
    PROVIDER_ID,
    _extract_text,
    _Recorder,
    _status,
    build_codex_config,
)
from rpent.planner.base import PlannerResult, strip_mcp_prefix
from rpent.planner.stateless.codex_errors import (
    classify_codex_failure,
    is_capacity_error,
)
from rpent.planner.stateless.history import (
    DEFAULT_MAX_INPUT_TOKENS,
    ContextBudgetExceededError,
    HistoryStore,
    render_history_first_prompt,
)
from rpent.planner.stateless.observation import ObservationCollector
from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools
from rpent.planner.utils.agent_runtime import AgentArtifacts, write_jsonl
from rpent.planner.utils.http_mcp_server import HttpMcpServer
from rpent.planner.utils.sdk import get_field, jsonable, unwrap
from rpent.session.codex_capture import finalize_codex_capture
from rpent.tools.toolkit import Toolkit
from rpent.utils.logging import get_logger

logger = get_logger("stateless.codex_driver")

_POST_ACCEPT_USAGE_WAIT_S = 0.8
_POST_INTERRUPT_TIMEOUT_S = 15.0
_CLEANUP_TIMEOUT_S = 5.0
_STREAM_CLEANUP_GRACE_S = 0.1
_INTERRUPT_TIMEOUT_S = _POST_INTERRUPT_TIMEOUT_S
_RETRY_BACKOFFS_S: tuple[float, ...] = (0.5, 1.0)
_CAPACITY_RETRY_BACKOFF_S = 0.25
_DEFAULT_CODE_TIMEOUT_S = 120.0
_DEFAULT_MAX_NO_CODE_RETRIES = 3

_NO_CODE_EXTRA_INSTRUCTION = (
    "Your previous turn did not execute a `python` tool call. "
    "You MUST call the `python` tool with executable Python code to make "
    "progress on the task (or call `robo.finish(...)` inside a `python` cell "
    "when the task is complete)."
)

_USAGE_KEYS = (
    "total_input_tokens",
    "total_cached_input_tokens",
    "total_output_tokens",
    "total_reasoning_output_tokens",
)
_USAGE_FIELD_PAIRS = (
    ("input_tokens", "inputTokens"),
    ("cached_input_tokens", "cachedInputTokens"),
    ("output_tokens", "outputTokens"),
    ("reasoning_output_tokens", "reasoningOutputTokens"),
)

# All 20 client-side Codex capabilities disabled in stateless mode so only
# RPent's single-cell MCP python tool is available to the model.
CODEX_STATELESS_DISABLED_FEATURES: tuple[str, ...] = (
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "multi_agent",
    "hooks",
    "browser_use",
    "browser_use_external",
    "browser_use_full_cdp_access",
    "computer_use",
    "image_generation",
    "code_mode",
    "goals",
    "sleep_tool",
    "skill_search",
    "skill_mcp_dependency_install",
    "view_image",
    "tool_suggest",
    "remote_plugin",
    "workspace_dependencies",
)
_DISABLED_FEATURES = CODEX_STATELESS_DISABLED_FEATURES

_STATELESS_OVERRIDES: tuple[str, ...] = (
    *(f"features.{feature}=false" for feature in CODEX_STATELESS_DISABLED_FEATURES),
    "features.skip_host_skill_discovery=true",
    "features.code_mode_host=true",
    "memories.use_memories=false",
    "memories.generate_memories=false",
    'developer_instructions=""',
    "tools.view_image=false",
    'web_search="disabled"',
)


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()


def _reject_host_mcp_servers(cwd: str) -> None:
    """Reject host or project Codex configs that declare active ``mcp_servers``."""
    cwd_path = Path(cwd).resolve()
    candidates = (
        _codex_home() / "config.toml",
        *(p / ".codex" / "config.toml" for p in (cwd_path, *cwd_path.parents)),
        Path("/etc/codex/config.toml"),
        Path("/etc/codex/managed_config.toml"),
    )
    hint = (
        "remove conflicting entries or use a separate CODEX_HOME "
        "(see docs: planner-codex-isolation)."
    )
    for path in dict.fromkeys(candidates):
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise RuntimeError(
                f"Cannot verify Codex MCP isolation in {path}: {exc}; {hint}"
            ) from exc
        servers = data.get("mcp_servers")
        if servers is not None and not isinstance(servers, dict):
            raise RuntimeError(f"Unexpected mcp_servers entry in {path}; {hint}")
        if isinstance(servers, dict) and "rpent" in servers:
            raise RuntimeError(
                f"Codex stateless mode refuses to start: {path} declares "
                f"[mcp_servers.rpent] (even when disabled, it overrides RPent's "
                f"submission server); {hint}"
            )
        active = sorted(
            str(k)
            for k, v in (servers or {}).items()
            if not (isinstance(v, dict) and v.get("enabled") is False)
        )
        if active:
            raise RuntimeError(
                f"Codex stateless mode refuses to start: {path} configures extra "
                f"mcp_servers ({', '.join(active)}) merged with RPent's override; "
                f"{hint}"
            )


def _disabled_host_skills_override(cwd: str) -> str | None:
    """Build a ``skills.config=[...]`` override disabling host ``SKILL.md`` files."""
    roots = (
        _codex_home() / "skills",
        Path.home() / ".agents" / "skills",
        Path(cwd) / ".agents" / "skills",
    )
    seen: set[Path] = set()
    seen_dirs: set[tuple[int, int]] = set()
    for root in roots:
        try:
            if not root.is_dir():
                continue
            root_stat = os.stat(root)
        except OSError:
            continue
        root_key = (root_stat.st_dev, root_stat.st_ino)
        if root_key in seen_dirs:
            continue
        seen_dirs.add(root_key)
        try:
            for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
                kept: list[str] = []
                for dirname in dirnames:
                    child = os.path.join(dirpath, dirname)
                    try:
                        child_stat = os.stat(child)
                    except OSError:
                        continue
                    dir_key = (child_stat.st_dev, child_stat.st_ino)
                    if dir_key in seen_dirs:
                        continue
                    seen_dirs.add(dir_key)
                    kept.append(dirname)
                dirnames[:] = kept
                if "SKILL.md" not in filenames:
                    continue
                try:
                    resolved = (Path(dirpath) / "SKILL.md").resolve()
                    if resolved.is_file():
                        seen.add(resolved)
                except OSError:
                    continue
        except OSError:
            continue
    if not seen:
        return None
    entries = [
        f"{{ path = {json.dumps(str(path), ensure_ascii=False)}, enabled = false }}"
        for path in sorted(seen)
    ]
    return f"skills.config=[{', '.join(entries)}]"


def _pin_model_catalog(
    output_dir: Path, model: str, *, codex_bin: str | None = None
) -> Path | None:
    """Snapshot credential-free local Codex model metadata for fixed-model runs."""
    homes = [_codex_home(), *([Path(codex_bin).parent.parent] if codex_bin else [])]
    source = next(
        (h / "models_cache.json" for h in homes if (h / "models_cache.json").is_file()),
        None,
    )
    if source is None:
        return None
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    models = data.get("models") if isinstance(data, dict) else None
    if not (
        isinstance(models, list)
        and any(isinstance(r, dict) and r.get("slug") == model for r in models)
    ):
        return None
    target = Path(output_dir) / "model-catalog.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps({"models": models}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return target


def build_stateless_codex_config(
    *,
    mcp_url: str,
    base_url: str | None,
    api_key: str | None,
    cwd: str,
    sandbox: str = "read-only",
    trace_root: Path | None = None,
    code_timeout_s: float = _DEFAULT_CODE_TIMEOUT_S,
    model: str | None = None,
    output_dir: Path | None = None,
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
        model: Optional model slug for pinning local model catalog metadata.
        output_dir: Optional directory for generated catalog metadata.

    Returns:
        Configured ``openai_codex.CodexConfig`` restricted to RPent's MCP server.
    """
    _reject_host_mcp_servers(cwd)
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
    catalog = (
        _pin_model_catalog(
            output_dir or Path(cwd),
            model,
            codex_bin=getattr(base_cfg, "codex_bin", None),
        )
        if base_url is None and model
        else None
    )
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
        'mcp_servers.rpent.tools.python.approval_mode="approve"',
        "mcp_servers.rpent.tools.python.output_token_limit=30000",
    ]
    if skills_override is not None:
        extra.append(skills_override)
    if catalog is not None:
        extra.append(f"model_catalog_json={json.dumps(str(catalog))}")
    if base_url:
        extra.extend(
            (
                f"model_providers.{PROVIDER_ID}.stream_max_retries=0",
                f"model_providers.{PROVIDER_ID}.request_max_retries=0",
            )
        )
    return replace(base_cfg, config_overrides=(*existing, *extra))


def _image_bytes(img: Any) -> bytes:
    if hasattr(img, "data"):
        return img.data
    return img.image_bytes


def _persist_turn_images(
    output_dir: Path | None, turn: int, images: Sequence[Any]
) -> list[dict[str, Any]]:
    """Save turn input images to ``output_dir/input-images/turn_NNNN_*``."""
    images_dir = Path(output_dir) / "input-images" if output_dir else None
    if images_dir is not None and images:
        images_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    for idx, img in enumerate(images):
        label = str(getattr(img, "label", "") or "")
        media_type = str(getattr(img, "media_type", "image/png") or "image/png")
        meta = getattr(img, "meta", None)
        entry: dict[str, Any] = {
            "label": label,
            **(meta if isinstance(meta, dict) else {}),
        }
        if images_dir is not None:
            raw_slug = str(
                (meta.get("camera") if isinstance(meta, dict) else None)
                or label
                or f"img{idx}"
            )
            slug = re.sub(r"[^A-Za-z0-9_-]+", "_", raw_slug).strip("_") or f"img{idx}"
            ext = "jpg" if media_type == "image/jpeg" else "png"
            path = images_dir / f"turn_{turn:04d}_{idx:02d}_{slug}.{ext}"
            path.write_bytes(_image_bytes(img))
            entry["path"] = f"input-images/{path.name}"
        records.append(entry)
    return records


def _int_any(mapping: Any, *keys: str) -> int:
    for key in keys:
        if (raw := get_field(mapping, key)) is not None:
            with contextlib.suppress(TypeError, ValueError):
                return int(raw)
    return 0


def _extract_usage_tuple(usage: Any) -> tuple[int, int, int, int]:
    """Extract ``(input, cached_input, output, reasoning_output)`` from token usage."""
    if usage is None:
        return (0, 0, 0, 0)
    buckets = [
        bucket
        for keys in (
            ("total", "total_token_usage", "totalTokenUsage"),
            ("last", "last_token_usage", "lastTokenUsage"),
        )
        if (bucket := next((v for k in keys if (v := get_field(usage, k))), None))
        is not None
    ] or [usage]
    for bucket in buckets:
        vals = tuple(_int_any(bucket, *pair) for pair in _USAGE_FIELD_PAIRS)
        if any(vals):
            return vals  # type: ignore[return-value]
    return (0, 0, 0, 0)


@dataclass
class _StatelessRecorder(_Recorder):
    """Extend ``_Recorder`` to accumulate usage and reasoning across ephemeral threads."""

    _turn_usage: tuple[int, int, int, int] = (0, 0, 0, 0)
    _turn_usage_observed: bool = False
    _turn_messages: list[str] = field(default_factory=list)
    _reasoning_deltas: dict[str, list[str]] = field(default_factory=dict)
    requests: int = 0

    def begin_turn(self) -> None:
        """Reset per-thread usage high-water mark, reasoning deltas, and text buffer."""
        self._turn_usage = (0, 0, 0, 0)
        self._turn_usage_observed = False
        self._turn_messages.clear()
        self._reasoning_deltas.clear()
        self.error = None

    @property
    def turn_usage_observed(self) -> bool:
        """Return whether token usage has been observed in the current turn."""
        return self._turn_usage_observed

    @property
    def turn_assistant_text(self) -> str:
        """Return concatenated assistant text produced during the current turn."""
        return "\n".join(self._turn_messages).strip()

    def stats(self) -> dict[str, object]:
        """Return recorder statistics including total model requests."""
        return {**super().stats(), "requests": self.requests}

    def observe(self, event: Any) -> str:
        method = str(get_field(event, "method", ""))
        payload = get_field(event, "payload")

        if method == "thread/tokenUsage/updated":
            usage_obj = get_field(payload, "token_usage") or get_field(
                payload, "tokenUsage"
            )
            if self._set_usage(usage_obj):
                return f"\n[agent] === model response {self.turns} ===\n"
            return ""

        if method in {"item/reasoning/summaryTextDelta", "item/reasoning/textDelta"}:
            delta = get_field(payload, "delta")
            if isinstance(delta, str) and delta:
                key = str(
                    get_field(payload, "item_id")
                    or get_field(payload, "itemId")
                    or "_default"
                )
                self._reasoning_deltas.setdefault(key, []).append(delta)
            return ""

        if method == "turn/completed":
            turn_obj = get_field(payload, "turn")
            self._set_usage(
                get_field(turn_obj, "token_usage")
                or get_field(turn_obj, "tokenUsage")
                or get_field(turn_obj, "usage")
            )
            return super().observe(event)

        return super().observe(event)

    def flush_reasoning(self) -> str:
        """Flush buffered partial reasoning deltas on turn completion or interrupt."""
        rendered: list[str] = []
        for parts in self._reasoning_deltas.values():
            text = "".join(parts).strip()
            if not text:
                continue
            self.dashboard_events.emit(
                TranscriptEvent({"type": "thinking", "text": text})
            )
            rendered.append(f"[codex-reasoning] {text}\n")
        self._reasoning_deltas.clear()
        return "".join(rendered)

    def _render_item(self, item: Any) -> str:
        unwrapped = unwrap(item)
        item_type = str(get_field(unwrapped, "type", ""))
        if item_type == "agentMessage":
            text = str(get_field(unwrapped, "text", "")).strip()
            if text:
                self._turn_messages.append(text)
            return super()._render_item(item)
        if item_type == "reasoning":
            item_id = get_field(unwrapped, "id")
            delta_text = "".join(
                self._reasoning_deltas.pop(str(item_id), ())
                if item_id is not None
                else ()
            ).strip()
            text = (
                _extract_text(
                    get_field(unwrapped, "summary") or get_field(unwrapped, "content")
                )
                or delta_text
            )
            if text:
                self.dashboard_events.emit(
                    TranscriptEvent({"type": "thinking", "text": text})
                )
                return f"[codex-reasoning] {text}\n"
            return ""
        return super()._render_item(item)

    def _set_usage(self, usage: Any) -> bool:
        if usage is None:
            return False
        current = _extract_usage_tuple(usage)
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
        self._turn_usage_observed = True
        self.turns += 1
        self.requests += 1
        self.dashboard_events.emit(
            UsageEvent(
                inp=self.usage["total_input_tokens"],
                out=self.usage["total_output_tokens"],
                tool_calls=self.tool_calls,
            )
        )
        return True


def _is_completed_rpent_python_call(item: Any) -> bool:
    """Return True only for a completed, error-free ``rpent`` ``python`` MCP call."""
    unwrapped = unwrap(item)
    if str(get_field(unwrapped, "type", "")) != "mcpToolCall":
        return False
    raw_tool = str(get_field(unwrapped, "tool", ""))
    server = str(get_field(unwrapped, "server", "") or "")
    if server:
        if server != "rpent":
            return False
    elif not raw_tool.startswith("mcp__rpent__"):
        return False
    if strip_mcp_prefix(raw_tool) != "python":
        return False
    if _status(unwrapped) != "completed":
        return False
    if get_field(unwrapped, "error") not in (None, ""):
        return False
    return True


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
        done, _ = await asyncio.wait((task,), timeout=max(0.01, timeout_s))
    except asyncio.CancelledError:
        task.cancel()
        raise
    if task in done:
        task.result()
        return True
    await _cancel_and_reap(task, min(grace_s, max(0.01, timeout_s)))
    return False


async def _safe_interrupt(
    turn_handle: Any, *, timeout_s: float = _CLEANUP_TIMEOUT_S
) -> bool:
    """Send ``turn_handle.interrupt()`` with bounded timeout, swallowing errors."""
    try:
        if await _await_bounded(turn_handle.interrupt(), timeout_s=timeout_s):
            return True
        logger.warning("Codex turn.interrupt() timed out after %.1fs", timeout_s)
        return False
    except Exception as exc:
        msg = str(getattr(exc, "message", exc)).lower()
        if "no active turn" not in msg:
            logger.warning("Codex turn.interrupt() failed: %s", exc)
        return False


async def _close_codex(
    codex: Any | None, *, timeout_s: float = _CLEANUP_TIMEOUT_S
) -> bool:
    if codex is None:
        return True
    try:
        if await _await_bounded(codex.close(), timeout_s=timeout_s):
            return True
        logger.warning("Codex close() timed out after %.1fs", timeout_s)
        return False
    except Exception as exc:
        logger.warning("Codex close() failed: %s", exc)
        return False


async def _stop_mcp_server(
    server: Any | None, *, timeout_s: float = _CLEANUP_TIMEOUT_S
) -> bool:
    if server is None:
        return True
    try:
        if await _await_bounded(asyncio.to_thread(server.stop), timeout_s=timeout_s):
            return True
        logger.warning("Codex MCP server stop() timed out after %.1fs", timeout_s)
        return False
    except Exception as exc:
        logger.warning("Codex MCP server stop() failed: %s", exc)
        return False


async def _cancel_policy_tools(
    policy_tools: StatelessCodePolicyTools, *, timeout_s: float = _CLEANUP_TIMEOUT_S
) -> bool:
    cancel_fn = getattr(policy_tools, "cancel_active_and_wait", None)
    if cancel_fn is None:
        return True
    try:
        if await _await_bounded(asyncio.to_thread(cancel_fn), timeout_s=timeout_s):
            return True
        logger.warning(
            "policy_tools.cancel_active_and_wait() timed out after %.1fs", timeout_s
        )
        return False
    except Exception as exc:
        logger.warning("policy_tools.cancel_active_and_wait() failed: %s", exc)
        return False


@dataclass
class _TurnOutcome:
    """Outcome of a single ephemeral Codex turn attempt."""

    error: str | None = None
    retryable: bool = False
    retry_kind: str | None = None
    needs_reset: bool = False
    cleanup_incomplete: bool = False
    timed_out: bool = False


async def _execute_ephemeral_turn(
    *,
    codex: Any,
    system_prompt: str,
    turn_inputs: list[Any],
    thread_options: dict[str, Any],
    turn_options: dict[str, Any],
    recorder: _StatelessRecorder,
    policy_tools: StatelessCodePolicyTools,
    deadline: float,
    output_file: Any,
    raw_file: Any,
) -> _TurnOutcome:
    """Run one ephemeral Codex thread and interrupt once ``rpent`` ``python`` completes."""
    loop = asyncio.get_running_loop()

    def _remaining() -> float:
        return deadline - loop.time()

    if _remaining() <= 0:
        return _TurnOutcome(timed_out=True, needs_reset=True)

    thread = await asyncio.wait_for(
        codex.thread_start(
            ephemeral=True,
            base_instructions=system_prompt,
            developer_instructions="",
            **thread_options,
        ),
        timeout=_remaining(),
    )
    if _remaining() <= 0:
        return _TurnOutcome(timed_out=True, needs_reset=True)

    turn_handle = await asyncio.wait_for(
        thread.turn(turn_inputs, **turn_options),
        timeout=_remaining(),
    )

    accepted_confirmed = False
    interrupt_sent = False
    interrupted_after_accept = False
    turn_finished = False
    terminal_status: str | None = None
    turn_failed_msg: str | None = None
    turn_failed_payload: Any = None
    stream_error: str | None = None
    stream_error_payload: Any = None
    retry_count = 0
    last_retry_error: str | None = None
    capacity_fast_aborted = False
    cleanup_incomplete = False
    needs_reset = False
    post_interrupt_timed_out = False
    wall_timed_out = False

    pending_next: asyncio.Task[Any] | None = None
    pending_int_deadline: float | None = None
    post_int_deadline: float | None = None
    stream_iter = aiter(turn_handle.stream())

    def _flush_reasoning() -> None:
        if flushed := recorder.flush_reasoning():
            output_file.write(flushed)
            output_file.flush()

    async def _interrupt_once() -> None:
        nonlocal interrupt_sent, cleanup_incomplete
        if not interrupt_sent:
            interrupt_sent = True
            if not await _safe_interrupt(turn_handle):
                cleanup_incomplete = True

    async def _interrupt_post_accept() -> None:
        nonlocal pending_int_deadline, post_int_deadline, interrupted_after_accept
        if interrupted_after_accept:
            return
        pending_int_deadline = None
        _flush_reasoning()
        await _interrupt_once()
        interrupted_after_accept = True
        post_int_deadline = min(deadline, loop.time() + _POST_INTERRUPT_TIMEOUT_S)

    try:
        while True:
            if interrupted_after_accept and post_int_deadline is not None:
                wait_deadline = post_int_deadline
            elif accepted_confirmed and pending_int_deadline is not None:
                wait_deadline = pending_int_deadline
            else:
                wait_deadline = deadline

            rem = wait_deadline - loop.time()
            if rem <= 0:
                timed_out_wait = True
            else:
                pending_next = pending_next or asyncio.create_task(
                    stream_iter.__anext__()
                )
                done, _ = await asyncio.wait((pending_next,), timeout=rem)
                timed_out_wait = pending_next not in done

            if timed_out_wait:
                grace_expired = (
                    accepted_confirmed
                    and not interrupted_after_accept
                    and pending_int_deadline is not None
                    and loop.time() < deadline
                )
                if grace_expired:
                    await _interrupt_post_accept()
                    continue
                if interrupted_after_accept:
                    post_interrupt_timed_out = True
                    needs_reset = True
                    cleanup_incomplete = True
                    logger.warning(
                        "Codex post-accept interrupt timed out after %.1fs",
                        _POST_INTERRUPT_TIMEOUT_S,
                    )
                    break
                wall_timed_out = True
                needs_reset = True
                await _interrupt_once()
                break

            assert pending_next is not None
            task, pending_next = pending_next, None
            try:
                event = task.result()
            except StopAsyncIteration:
                break

            method = str(get_field(event, "method", ""))
            payload = get_field(event, "payload")
            write_jsonl(raw_file, {"method": method, "payload": jsonable(payload)})
            if rendered := recorder.observe(event):
                output_file.write(rendered)
                output_file.flush()

            if method == "thread/tokenUsage/updated":
                if (
                    accepted_confirmed
                    and not interrupted_after_accept
                    and recorder.turn_usage_observed
                ):
                    await _interrupt_post_accept()
            elif method == "item/started":
                if accepted_confirmed and not interrupted_after_accept:
                    await _interrupt_post_accept()
            elif method == "item/completed":
                if not accepted_confirmed and _is_completed_rpent_python_call(
                    get_field(payload, "item")
                ):
                    accepted_confirmed = True
                    if recorder.turn_usage_observed or _POST_ACCEPT_USAGE_WAIT_S <= 0:
                        await _interrupt_post_accept()
                    else:
                        pending_int_deadline = min(
                            deadline, loop.time() + _POST_ACCEPT_USAGE_WAIT_S
                        )
            elif method in {"error", "fatal"}:
                will_retry = bool(get_field(payload, "will_retry", False))
                summary = json.dumps(
                    jsonable(payload), ensure_ascii=False, default=str
                )[:500]
                if not will_retry:
                    stream_error = summary
                    stream_error_payload = payload
                else:
                    retry_count += 1
                    last_retry_error = summary
                    if (
                        not accepted_confirmed
                        and policy_tools.cells_in_turn == 0
                        and is_capacity_error(payload)
                    ):
                        capacity_fast_aborted = True
                        needs_reset = True
                        logger.warning(
                            "Codex turn aborting immediately on capacity retry: %s",
                            summary,
                        )
                        await _interrupt_once()
                        break
            elif method == "turn/completed":
                turn_finished = True
                terminal = get_field(payload, "turn")
                terminal_status = _status(terminal)
                if terminal_status == "failed":
                    err_obj = get_field(terminal, "error")
                    turn_failed_payload = err_obj
                    msg = str(
                        get_field(err_obj, "message", err_obj or "Codex turn failed")
                    )
                    details = get_field(err_obj, "additional_details")
                    turn_failed_msg = (
                        f"{msg}: {details}"
                        if details and str(details) not in msg
                        else msg
                    )
                else:
                    detail = get_field(terminal, "error")
                    if detail and not (
                        terminal_status == "interrupted" and interrupt_sent
                    ):
                        turn_failed_payload = detail
                        turn_failed_msg = str(get_field(detail, "message", detail))
                break
    finally:
        _flush_reasoning()
        if pending_next is not None and not await _cancel_and_reap(
            pending_next, _STREAM_CLEANUP_GRACE_S
        ):
            cleanup_incomplete = True
            needs_reset = True
        if not interrupt_sent and not turn_finished:
            with contextlib.suppress(Exception):
                await _interrupt_once()

    if wall_timed_out:
        return _TurnOutcome(
            timed_out=True,
            needs_reset=True,
            cleanup_incomplete=cleanup_incomplete,
        )

    if capacity_fast_aborted and policy_tools.cells_in_turn == 0:
        msg = (
            f"Codex turn aborted on upstream capacity retry "
            f"(retries={retry_count}, last_retry={last_retry_error})"
        )
        return _TurnOutcome(
            error=msg,
            retryable=True,
            retry_kind="capacity_fast_retry",
            needs_reset=True,
            cleanup_incomplete=cleanup_incomplete,
        )

    if post_interrupt_timed_out:
        if policy_tools.cells_in_turn > 0:
            return _TurnOutcome(
                error=None,
                needs_reset=True,
                cleanup_incomplete=True,
            )
        return _TurnOutcome(
            error=(
                f"Codex post-accept interrupt timed out after "
                f"{_POST_INTERRUPT_TIMEOUT_S:g}s"
            ),
            retryable=False,
            needs_reset=True,
            cleanup_incomplete=True,
        )

    if not turn_finished:
        if policy_tools.cells_in_turn > 0 and policy_tools.finish_result is not None:
            return _TurnOutcome(
                error=None,
                needs_reset=True,
                cleanup_incomplete=cleanup_incomplete,
            )
        raise openai_codex.TransportClosedError(
            "Codex turn stream ended without turn/completed"
        )

    err_msg = turn_failed_msg or stream_error or recorder.error
    if err_msg is not None:
        classification = classify_codex_failure(
            turn_failed_payload,
            stream_error_payload,
            err_msg,
            stream_error,
            retry_count=retry_count,
        )
        return _TurnOutcome(
            error=err_msg,
            retryable=classification.retryable and policy_tools.cells_in_turn == 0,
            retry_kind=classification.retry_kind,
            needs_reset=True,
            cleanup_incomplete=cleanup_incomplete,
        )

    if terminal_status == "interrupted" and not interrupt_sent:
        msg = "Codex turn was unexpectedly interrupted"
        classification = classify_codex_failure(msg, retry_count=retry_count)
        return _TurnOutcome(
            error=msg,
            retryable=classification.retryable and policy_tools.cells_in_turn == 0,
            retry_kind=classification.retry_kind,
            needs_reset=True,
            cleanup_incomplete=cleanup_incomplete,
        )

    if terminal_status not in {"completed", "interrupted"}:
        return _TurnOutcome(
            error=f"Codex turn ended with unexpected status {terminal_status!r}",
            retryable=False,
            needs_reset=True,
            cleanup_incomplete=cleanup_incomplete,
        )

    return _TurnOutcome(
        error=None,
        needs_reset=needs_reset,
        cleanup_incomplete=cleanup_incomplete,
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
    sandbox: str = "read-only",
    timeout_s: float = 600.0,
    context_window: int | None = None,
    no_images: bool = False,
    output_path: Path | None = None,
    trace_root: Path | None = None,
    code_timeout_s: float = _DEFAULT_CODE_TIMEOUT_S,
    max_no_code_retries: int = _DEFAULT_MAX_NO_CODE_RETRIES,
    retry_backoffs_s: Sequence[float] | None = None,
    finalize_trace: bool = True,
) -> PlannerResult:
    """Run a stateless multi-turn Codex loop mounting ``StatelessCodePolicyTools``.

    Each turn collects a fresh observation snapshot, renders a deterministic
    history-first prompt, starts an ephemeral Codex thread, and interrupts the
    turn as soon as the single ``python`` MCP tool call completes.
    """
    output_dir_path = Path(output_dir)
    if isinstance(toolkit, CodePolicyTools) and not isinstance(
        toolkit, StatelessCodePolicyTools
    ):
        raise TypeError(
            "Stateless Codex planner requires StatelessCodePolicyTools or a raw "
            "robot Toolkit, not CodePolicyTools"
        )
    owns_policy_tools = not isinstance(toolkit, StatelessCodePolicyTools)
    policy_tools: StatelessCodePolicyTools = (
        toolkit
        if isinstance(toolkit, StatelessCodePolicyTools)
        else StatelessCodePolicyTools(
            toolkit,
            output_dir=output_dir_path,
            timeout_s=code_timeout_s,
            include_images=not no_images,
        )
    )
    effective_code_timeout = float(policy_tools.execution_limits["timeout_s"])
    artifacts = AgentArtifacts(
        "codex_stateless",
        output_path,
        directory=output_dir_path if output_path is None else None,
    )
    recorder = _StatelessRecorder(dashboard_events=dashboard_events)
    history = HistoryStore()
    collector = ObservationCollector(
        toolkit, no_images=no_images, policy_tools=policy_tools
    )

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if cwd is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="rpent_stateless_codex_")
        effective_cwd = temp_dir.name
        effective_thread_options = {**thread_options, "cwd": effective_cwd}
        effective_turn_options = {**turn_options, "cwd": effective_cwd}
    else:
        effective_cwd = cwd
        effective_thread_options = dict(thread_options)
        effective_turn_options = dict(turn_options)

    model = effective_thread_options.get("model") or effective_turn_options.get("model")
    backoffs = (
        tuple(retry_backoffs_s) if retry_backoffs_s is not None else _RETRY_BACKOFFS_S
    )

    server: Any | None = None
    codex: Any | None = None
    config: Any | None = None
    turn = 0
    cells_executed = 0
    no_code_retries = 0
    extra_instruction: str | None = None
    error: str | None = None
    stop_reason: str | None = None
    cleanup_incomplete = False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    try:
        capture_state = policy_tools.state
    except RuntimeError:
        capture_state = None

    async def _reset_runtime() -> None:
        nonlocal codex, server, config, cleanup_incomplete
        if codex is not None:
            if not await _close_codex(codex):
                cleanup_incomplete = True
            codex = None
        if server is not None:
            if not await _stop_mcp_server(server):
                cleanup_incomplete = True
            server = None
        config = None

    async def _ensure_runtime() -> Any:
        nonlocal codex, server, config
        if server is None:
            new_server = HttpMcpServer(policy_tools)
            mcp_url = await asyncio.to_thread(new_server.start)
            server = new_server
            config = build_stateless_codex_config(
                mcp_url=mcp_url,
                base_url=base_url,
                api_key=api_key,
                cwd=effective_cwd,
                sandbox=sandbox,
                trace_root=trace_root,
                code_timeout_s=effective_code_timeout,
                model=model,
                output_dir=output_dir_path,
            )
        if codex is None:
            codex = openai_codex.AsyncCodex(config)
        return codex

    policy_tools.set_cell_callback(history.append_cell)
    try:
        await _ensure_runtime()
        with (
            artifacts.output_path.open("w") as output_file,
            artifacts.raw_stream_path.open("w") as raw_file,
        ):
            while cells_executed < max_turns:
                if loop.time() >= deadline:
                    stop_reason = "timeout"
                    error = f"Codex stateless timed out after {timeout_s}s"
                    break
                turn += 1
                policy_tools.begin_turn(turn)
                snapshot = collector.collect()
                try:
                    prompt_text = render_history_first_prompt(
                        task_prompt=user_message,
                        history=history,
                        observation=snapshot,
                        turn=turn,
                        max_turns=max_turns,
                        namespace_epoch=policy_tools.namespace_epoch,
                        execution_limits={
                            **policy_tools.execution_limits,
                            "max_cells": max_turns,
                        },
                        context_window=context_window or DEFAULT_MAX_INPUT_TOKENS,
                        system_prompt=system_prompt,
                        extra_instruction=extra_instruction,
                    )
                except ContextBudgetExceededError as exc:
                    stop_reason = "planner_error"
                    error = str(exc)
                    break
                turn_inputs: list[Any] = [openai_codex.TextInput(text=prompt_text)]
                if snapshot.images and not no_images:
                    _persist_turn_images(output_dir_path, turn, snapshot.images)
                    for img in snapshot.images:
                        if img.label:
                            turn_inputs.append(openai_codex.TextInput(text=img.label))
                        b64 = base64.b64encode(_image_bytes(img)).decode("ascii")
                        turn_inputs.append(
                            openai_codex.ImageInput(
                                url=f"data:{img.media_type};base64,{b64}"
                            )
                        )

                turn_error: str | None = None
                for attempt in range(len(backoffs) + 1):
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        stop_reason = "timeout"
                        error = f"Codex stateless timed out after {timeout_s}s"
                        break
                    recorder.begin_turn()
                    try:
                        active_codex = await _ensure_runtime()
                        outcome = await _execute_ephemeral_turn(
                            codex=active_codex,
                            system_prompt=system_prompt,
                            turn_inputs=turn_inputs,
                            thread_options=effective_thread_options,
                            turn_options=effective_turn_options,
                            recorder=recorder,
                            policy_tools=policy_tools,
                            deadline=deadline,
                            output_file=output_file,
                            raw_file=raw_file,
                        )
                    except asyncio.TimeoutError:
                        stop_reason = "timeout"
                        error = f"Codex stateless timed out after {timeout_s}s"
                        await _reset_runtime()
                        break
                    except Exception as exc:
                        await _reset_runtime()
                        if policy_tools.finish_result is not None:
                            stop_reason = "finish"
                            break
                        err_text = f"{type(exc).__name__}: {exc}"
                        classification = classify_codex_failure(exc, err_text)
                        if (
                            policy_tools.cells_in_turn == 0
                            and classification.retryable
                            and attempt < len(backoffs)
                        ):
                            raw_backoff = backoffs[attempt]
                            if classification.retry_kind == "capacity_fast_retry":
                                raw_backoff = min(
                                    raw_backoff, _CAPACITY_RETRY_BACKOFF_S
                                )
                            rem_after = deadline - loop.time()
                            if rem_after <= 0:
                                stop_reason = "timeout"
                                error = f"Codex stateless timed out after {timeout_s}s"
                                break
                            sleep_s = min(raw_backoff, rem_after)
                            logger.warning(
                                "Codex stateless turn %d transient error (%s); "
                                "retrying in %.2fs",
                                turn,
                                exc,
                                sleep_s,
                            )
                            if sleep_s > 0:
                                await asyncio.sleep(sleep_s)
                            continue
                        stop_reason = "planner_error"
                        error = err_text
                        break

                    if outcome.cleanup_incomplete:
                        cleanup_incomplete = True
                    if outcome.needs_reset:
                        await _reset_runtime()
                    if outcome.timed_out:
                        stop_reason = "timeout"
                        error = f"Codex stateless timed out after {timeout_s}s"
                        break
                    if outcome.error is None:
                        turn_error = None
                        break
                    if policy_tools.finish_result is not None:
                        stop_reason = "finish"
                        break
                    if (
                        policy_tools.cells_in_turn == 0
                        and outcome.retryable
                        and attempt < len(backoffs)
                    ):
                        raw_backoff = backoffs[attempt]
                        if outcome.retry_kind == "capacity_fast_retry":
                            raw_backoff = min(raw_backoff, _CAPACITY_RETRY_BACKOFF_S)
                        rem_after = deadline - loop.time()
                        if rem_after <= 0:
                            stop_reason = "timeout"
                            error = f"Codex stateless timed out after {timeout_s}s"
                            break
                        sleep_s = min(raw_backoff, rem_after)
                        logger.warning(
                            "Codex stateless turn %d retryable failure (%s, kind=%s); "
                            "retrying in %.2fs",
                            turn,
                            outcome.error,
                            outcome.retry_kind,
                            sleep_s,
                        )
                        if sleep_s > 0:
                            await asyncio.sleep(sleep_s)
                        continue
                    turn_error = outcome.error
                    break

                cells_executed += policy_tools.cells_in_turn
                if stop_reason is not None:
                    break
                if policy_tools.finish_result is not None:
                    stop_reason = "finish"
                    break
                if turn_error is not None:
                    stop_reason = "planner_error"
                    error = turn_error
                    break
                if policy_tools.cells_in_turn == 0:
                    note = recorder.turn_assistant_text or "(no python cell executed)"
                    history.append_note(turn, note)
                    no_code_retries += 1
                    if no_code_retries > max_no_code_retries:
                        stop_reason = "model_output"
                        error = (
                            f"Codex stateless produced no python cell for "
                            f"{no_code_retries} consecutive turns"
                        )
                        break
                    extra_instruction = _NO_CODE_EXTRA_INSTRUCTION
                else:
                    no_code_retries = 0
                    extra_instruction = None
            else:
                stop_reason = "tool_limit"

            if error:
                output_file.write(f"\n[{artifacts.backend}] {error}\n")
                write_jsonl(raw_file, {"type": "error", "message": error})
    finally:
        if not await _cancel_policy_tools(policy_tools):
            cleanup_incomplete = True
        await _reset_runtime()
        policy_tools.set_cell_callback(None)
        if owns_policy_tools:
            policy_tools.close()
        if temp_dir is not None:
            with contextlib.suppress(Exception):
                temp_dir.cleanup()
        capture_stats = (
            finalize_codex_capture(capture_state, trace_root)
            if finalize_trace and trace_root is not None and capture_state is not None
            else None
        )

    last_message_path = artifacts.sidecar(".last")
    if recorder.final_response is not None:
        last_message_path.write_text(recorder.final_response)
    stats: dict[str, Any] = {**recorder.stats(), "turns_used": cells_executed}
    if capture_stats is not None:
        stats["codex_trace"] = {
            "sdk_version": openai_codex.__version__,
            **capture_stats,
        }
    return artifacts.result(
        finish_result=policy_tools.finish_result,
        final_response=recorder.final_response,
        stats=stats,
        stop_reason=stop_reason,
        error=error,
        cleanup_complete=not cleanup_incomplete,
        last_message_path=last_message_path,
    )
