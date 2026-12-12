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
import inspect
import json
import math
import os
import queue
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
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
from rpent.planner.base import (
    PlannerCancellation,
    PlannerResult,
    cancel_and_wait,
    strip_mcp_prefix,
)
from rpent.planner.stateless.artifacts import StatelessArtifacts, build_stop_info
from rpent.planner.stateless.codex_errors import (
    classify_codex_error,
    is_capacity_error,
)
from rpent.planner.stateless.history import (
    DEFAULT_MAX_INPUT_TOKENS,
    ContextBudgetExceededError,
    HistoryStore,
    render_history_first_prompt,
)
from rpent.planner.stateless.observation import ObservationCollector
from rpent.planner.stateless.policy_tools import (
    StatelessCodePolicyTools,
    validate_program,
)
from rpent.planner.stateless.retry import (
    DEFAULT_RETRY_BACKOFFS_S,
    AsyncTimeout,
    RetryBudget,
    RetryStats,
    WallBudgetExhaustedError,
    run_with_transient_retries,
)
from rpent.planner.utils.agent_runtime import AgentArtifacts, write_jsonl
from rpent.planner.utils.http_mcp_server import HttpMcpServer
from rpent.planner.utils.sdk import get_field, jsonable, unwrap
from rpent.prompt.stateless_code import adapt_stateless_system_prompt
from rpent.session.codex_capture import finalize_codex_capture
from rpent.tools.base import ToolResult
from rpent.tools.toolkit import Toolkit
from rpent.utils.logging import get_logger

logger = get_logger("stateless.codex_driver")

DEFAULT_CODEX_TURN_TIMEOUT_S = 1800.0
DEFAULT_TURN_TIMEOUT_S = DEFAULT_CODEX_TURN_TIMEOUT_S

_POST_ACCEPT_ITEM_WAIT_S = 5.0
_POST_ACCEPT_USAGE_WAIT_S = 0.8
_POST_INTERRUPT_TIMEOUT_S = 15.0
_CANCEL_DRAIN_TIMEOUT_S = 1.0
_CLEANUP_TIMEOUT_S = 5.0
_STREAM_CLEANUP_GRACE_S = 0.1
_INTERRUPT_TIMEOUT_S = _POST_INTERRUPT_TIMEOUT_S
_DEFAULT_CODE_TIMEOUT_S = 120.0
_DEFAULT_SUBMISSION_MCP_TIMEOUT_S = 30
_DEFAULT_MAX_NO_CODE_RETRIES = 3
_ONE_CELL_ERROR = "Only one python cell is allowed per turn in stateless mode"

_NO_CODE_EXTRA_INSTRUCTION = (
    "Your previous turn did not execute a `tools.mcp__rpent__python` tool call. "
    "You MUST call the `tools.mcp__rpent__python` tool with executable Python code "
    "to make progress on the task (or call `robo.finish(...)` inside a Python cell "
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
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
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
    cwd_path = Path(cwd).resolve()
    roots = (
        _codex_home() / "skills",
        Path.home() / ".agents" / "skills",
        *(p / ".agents" / "skills" for p in (cwd_path, *cwd_path.parents)),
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
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({"models": models}, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
    except OSError as exc:
        logger.warning("Failed to write pinned Codex model catalog %s: %s", target, exc)
        return None
    return target


def build_stateless_codex_config(
    *,
    mcp_url: str,
    base_url: str | None,
    api_key: str | None,
    cwd: str,
    sandbox: str = "read-only",
    trace_root: Path | None = None,
    tool_timeout_sec: int = _DEFAULT_SUBMISSION_MCP_TIMEOUT_S,
    model: str | None = None,
    output_dir: Path | None = None,
) -> Any:
    """Build an isolated ``openai_codex.CodexConfig`` for stateless turns.

    Args:
        mcp_url: URL of the in-process RPent MCP submission server.
        base_url: Custom Responses-compatible endpoint, or ``None``.
        api_key: API key exported to the Codex child process, or ``None``.
        cwd: Working directory passed to the Codex child process.
        sandbox: Sandbox mode name for the Codex child process.
        trace_root: Optional directory for native Codex rollout traces.
        tool_timeout_sec: Lightweight MCP submission timeout in seconds (default 30s).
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
    effective_tool_timeout = max(1, int(tool_timeout_sec))
    skills_override = _disabled_host_skills_override(cwd)
    catalog = (
        _pin_model_catalog(
            output_dir,
            model,
            codex_bin=getattr(base_cfg, "codex_bin", None),
        )
        if base_url is None and model and output_dir is not None
        else None
    )
    existing = tuple(
        item
        for item in (base_cfg.config_overrides or ())
        if skills_override is None or not item.startswith("skills.config=")
    )
    extra: list[str] = [
        *_STATELESS_OVERRIDES,
        f"mcp_servers.rpent.tool_timeout_sec={effective_tool_timeout}",
        'mcp_servers.rpent.enabled_tools=["python"]',
        "mcp_servers.rpent.required=true",
        'mcp_servers.rpent.tools.python.approval_mode="approve"',
        "mcp_servers.rpent.tools.python.output_token_limit=30000",
    ]
    if not any(
        item.startswith("mcp_servers.rpent.default_tools_approval_mode=")
        for item in existing
    ):
        extra.append('mcp_servers.rpent.default_tools_approval_mode="approve"')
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


class _TurnSubmissionGate:
    """Thread-safe single-cell submission gate decoupling MCP from robot execution."""

    def __init__(
        self,
        artifacts: StatelessArtifacts | None = None,
        *,
        max_invalid_attempts: int = 3,
    ) -> None:
        self._lock = threading.Lock()
        self._artifacts = artifacts
        self._max_invalid_attempts = max(1, int(max_invalid_attempts))
        self._open = False
        self._turn = 0
        self._next_cell_index = 0
        self._accepted_code: str | None = None
        self._accepted_args: dict[str, Any] | None = None
        self._cell_id: str | None = None
        self._accepted_tool_call_id: str | None = None
        self._submission_attempts: list[dict[str, Any]] = []
        self._invalid_attempts = 0
        self._invalid_attempts_exhausted = False
        self._on_accepted: Callable[[], None] | None = None
        self._on_invalid_exhausted: Callable[[], None] | None = None

    @property
    def accepted_code(self) -> str | None:
        with self._lock:
            return self._accepted_code

    @property
    def accepted_args(self) -> dict[str, Any] | None:
        with self._lock:
            return (
                dict(self._accepted_args) if self._accepted_args is not None else None
            )

    @property
    def cell_id(self) -> str | None:
        with self._lock:
            return self._cell_id

    @property
    def accepted_tool_call_id(self) -> str | None:
        with self._lock:
            return self._accepted_tool_call_id

    @property
    def submission_attempts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._submission_attempts]

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._open

    @property
    def invalid_attempts_exhausted(self) -> bool:
        with self._lock:
            return self._invalid_attempts_exhausted

    def set_accepted_tool_call_id(self, tool_call_id: str) -> None:
        """Backfill ``accepted_tool_call_id`` from a completed MCP tool item."""
        if not tool_call_id:
            return
        with self._lock:
            if self._accepted_tool_call_id is not None:
                return
            self._accepted_tool_call_id = tool_call_id
            for entry in reversed(self._submission_attempts):
                if entry.get("accepted") is True and entry.get("tool_call_id") is None:
                    entry["tool_call_id"] = tool_call_id
                    break
            turn = self._turn
            code = self._accepted_code
            args_copy = (
                dict(self._accepted_args) if self._accepted_args is not None else None
            )
            cell_id = self._cell_id
        if (
            self._artifacts is not None
            and code is not None
            and args_copy is not None
            and turn > 0
        ):
            self._artifacts.save_submission(
                turn=turn,
                code=code,
                arguments=args_copy,
                cell_id=cell_id,
                tool_call_id=tool_call_id,
                receipt={
                    "accepted": True,
                    "cell_id": cell_id,
                    "planner_turn": turn,
                    "tool_call_id": tool_call_id,
                    "motion_attempted": False,
                },
            )

    def reset(self) -> None:
        """Reset gate state between turns before opening the next attempt."""
        with self._lock:
            self._open = False
            self._turn = 0
            self._next_cell_index = 0
            self._accepted_code = None
            self._accepted_args = None
            self._cell_id = None
            self._accepted_tool_call_id = None
            self._submission_attempts = []
            self._invalid_attempts = 0
            self._invalid_attempts_exhausted = False
            self._on_accepted = None
            self._on_invalid_exhausted = None

    def open(
        self,
        turn: int,
        *,
        next_cell_index: int | None = None,
        on_accepted: Callable[[], None] | None = None,
        on_invalid_exhausted: Callable[[], None] | None = None,
    ) -> None:
        """Open the gate for a new turn attempt."""
        with self._lock:
            self._open = True
            self._turn = turn
            self._next_cell_index = (
                next_cell_index if next_cell_index is not None else turn
            )
            self._accepted_code = None
            self._accepted_args = None
            self._cell_id = None
            self._accepted_tool_call_id = None
            self._submission_attempts = []
            self._invalid_attempts = 0
            self._invalid_attempts_exhausted = False
            self._on_accepted = on_accepted
            self._on_invalid_exhausted = on_invalid_exhausted

    def close(self) -> bool:
        """Atomically close the gate and return whether code was already accepted."""
        with self._lock:
            self._open = False
            self._on_accepted = None
            self._on_invalid_exhausted = None
            return self._accepted_code is not None

    def submit(
        self, args: dict[str, Any], *, tool_call_id: str | None = None
    ) -> dict[str, Any]:
        """Validate and accept at most one ``python(code=...)`` submission per turn."""
        on_invalid_exhausted: Callable[[], None] | None = None
        invalid_receipt: dict[str, Any] | None = None
        with self._lock:
            if not self._open or self._accepted_code is not None:
                receipt: dict[str, Any] = {
                    "accepted": False,
                    "code": "cell_limit",
                    "error": _ONE_CELL_ERROR,
                }
                if self._turn > 0:
                    self._submission_attempts.append(
                        {
                            "attempt": len(self._submission_attempts) + 1,
                            "accepted": False,
                            "code": "cell_limit",
                            "error": _ONE_CELL_ERROR,
                            "tool_call_id": tool_call_id,
                        }
                    )
                return receipt

            try:
                code = validate_program(args)
            except (ValueError, TypeError, SyntaxError) as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                self._invalid_attempts += 1
                exhausted = self._invalid_attempts >= self._max_invalid_attempts
                if exhausted:
                    self._open = False
                    self._invalid_attempts_exhausted = True
                    self._on_accepted = None
                    on_invalid_exhausted = self._on_invalid_exhausted
                    self._on_invalid_exhausted = None
                self._submission_attempts.append(
                    {
                        "attempt": len(self._submission_attempts) + 1,
                        "accepted": False,
                        "code": "invalid_submission",
                        "error": err_msg,
                        "tool_call_id": tool_call_id,
                    }
                )
                invalid_receipt = {
                    "accepted": False,
                    "code": "invalid_submission",
                    "error": err_msg,
                }
                if exhausted:
                    invalid_receipt["invalid_attempts_exhausted"] = True
            else:
                turn = self._turn
                cell_id = f"cell_{self._next_cell_index:06d}"
                args_copy = dict(args)
                receipt = {
                    "accepted": True,
                    "cell_id": cell_id,
                    "planner_turn": turn,
                    "motion_attempted": False,
                }
                self._accepted_code = code
                self._accepted_args = args_copy
                self._cell_id = cell_id
                self._accepted_tool_call_id = tool_call_id
                self._open = False
                self._submission_attempts.append(
                    {
                        "attempt": len(self._submission_attempts) + 1,
                        "accepted": True,
                        "cell_id": cell_id,
                        "tool_call_id": tool_call_id,
                    }
                )
                on_accepted = self._on_accepted
                self._on_accepted = None
                self._on_invalid_exhausted = None

        if invalid_receipt is not None:
            if on_invalid_exhausted is not None:
                try:
                    on_invalid_exhausted()
                except Exception as exc:
                    logger.warning("on_invalid_exhausted callback failed: %s", exc)
            return invalid_receipt

        if self._artifacts is not None:
            self._artifacts.save_submission(
                turn=turn,
                code=code,
                arguments=args_copy,
                cell_id=cell_id,
                tool_call_id=tool_call_id,
                receipt=receipt,
            )
        if on_accepted is not None:
            try:
                on_accepted()
            except Exception as exc:
                logger.warning("on_accepted callback failed: %s", exc)
        return receipt


@dataclass(frozen=True)
class _SubmissionToolDecl:
    """Minimal tool declaration compatible with ``HttpMcpServer``."""

    name: str
    description: str
    input_schema: dict[str, Any]


_PYTHON_SUBMISSION_TOOL_DECL = _SubmissionToolDecl(
    name="python",
    description=(
        "Submit one Python cell to execute against the robot API `robo` in a "
        "persistent session. Prefer bounded loops with explicit feedback checks."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": (
                    "Python source. Prefer bounded loops with explicit feedback checks."
                ),
            }
        },
        "required": ["code"],
        "additionalProperties": False,
    },
)


class _SubmissionMcpToolkit:
    """Lightweight Toolkit adapter mounted on ``HttpMcpServer`` for submission-only MCP."""

    def __init__(self, gate: _TurnSubmissionGate) -> None:
        self._gate = gate
        self._tools: dict[str, _SubmissionToolDecl] = {
            "python": _PYTHON_SUBMISSION_TOOL_DECL
        }

    @property
    def gate(self) -> _TurnSubmissionGate:
        return self._gate

    @property
    def state(self) -> Any:
        raise RuntimeError("Submission toolkit is not bound to a session state")

    @property
    def tools(self) -> dict[str, _SubmissionToolDecl]:
        return dict(self._tools)

    def list_tools(self) -> list[_SubmissionToolDecl]:
        return [_PYTHON_SUBMISSION_TOOL_DECL]

    get_tool_definitions = list_tools

    def execute_tool(self, name: str, input_dict: dict[str, Any]) -> ToolResult:
        if name != "python":
            return ToolResult(
                data={
                    "accepted": False,
                    "code": "unknown_tool",
                    "error": f"Unknown tool: {name}",
                }
            )
        receipt = self._gate.submit(input_dict)
        return ToolResult(data=receipt)

    def cancel_active_and_wait(self) -> None:
        return None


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
    _attempt_usage: tuple[int, int, int, int] = (0, 0, 0, 0)
    _turn_usage_observed: bool = False
    _attempt_usage_observed: bool = False
    _turn_messages: list[str] = field(default_factory=list)
    _reasoning_deltas: dict[str, list[str]] = field(default_factory=dict)
    requests: int = 0
    tool_calls_getter: Callable[[], int] | None = None

    def begin_turn(self) -> None:
        """Reset per-turn accumulated usage and current attempt buffers."""
        self._turn_usage = (0, 0, 0, 0)
        self._turn_usage_observed = False
        self.begin_attempt()

    def begin_attempt(self) -> None:
        """Reset per-thread high-water mark and buffers without clearing turn usage."""
        self._attempt_usage = (0, 0, 0, 0)
        self._attempt_usage_observed = False
        self._turn_messages.clear()
        self._reasoning_deltas.clear()
        self.error = None

    @property
    def turn_usage_observed(self) -> bool:
        """Return whether token usage has been observed in the current attempt."""
        return self._attempt_usage_observed

    @property
    def turn_assistant_text(self) -> str:
        """Return concatenated assistant text produced during the current turn."""
        return "\n".join(self._turn_messages).strip()

    @property
    def turn_usage_dict(self) -> dict[str, int]:
        """Return per-turn token usage counters as a JSON-friendly dict."""
        inp, cached, out, reasoning = self._turn_usage
        return {
            "input_tokens": inp,
            "cached_input_tokens": cached,
            "output_tokens": out,
            "reasoning_output_tokens": reasoning,
        }

    def stats(self) -> dict[str, object]:
        """Return recorder statistics including total model requests."""
        return {
            **super().stats(),
            "reasoning_output_tokens": self.usage["total_reasoning_output_tokens"],
            "requests": self.requests,
        }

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
            delta_key = str(item_id) if item_id is not None else "_default"
            delta_text = "".join(self._reasoning_deltas.pop(delta_key, ())).strip()
            text = (
                _extract_text(get_field(unwrapped, "summary"))
                or _extract_text(get_field(unwrapped, "content"))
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
            for new, old in zip(current, self._attempt_usage, strict=True)
        )
        if not any(deltas):
            return False
        self._attempt_usage = tuple(
            max(new, old) for new, old in zip(current, self._attempt_usage, strict=True)
        )
        self._turn_usage = tuple(
            acc + delta for acc, delta in zip(self._turn_usage, deltas, strict=True)
        )
        for key, delta in zip(_USAGE_KEYS, deltas, strict=True):
            self.usage[key] += delta
        self.usage_observed = True
        self._turn_usage_observed = True
        self._attempt_usage_observed = True
        self.turns += 1
        self.requests += 1
        self.dashboard_events.emit(
            UsageEvent(
                inp=self.usage["total_input_tokens"],
                out=self.usage["total_output_tokens"],
                tool_calls=(
                    self.tool_calls_getter()
                    if self.tool_calls_getter is not None
                    else self.tool_calls
                ),
            )
        )
        return True


def _is_matching_rpent_python_call(
    item: Any, *, expected_args: Mapping[str, Any] | None = None
) -> bool:
    """Return True for an ``rpent`` ``python`` MCP call whose arguments match."""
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
    if expected_args is not None:
        raw_args = get_field(unwrapped, "arguments")
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except json.JSONDecodeError:
                return False
        elif not isinstance(raw_args, Mapping):
            raw_args = jsonable(raw_args)
        if not isinstance(raw_args, Mapping) or dict(raw_args) != dict(expected_args):
            return False
    return True


def _is_completed_rpent_python_call(
    item: Any, *, expected_args: Mapping[str, Any] | None = None
) -> bool:
    """Return True only for a completed, error-free ``rpent`` ``python`` MCP call."""
    if not _is_matching_rpent_python_call(item, expected_args=expected_args):
        return False
    unwrapped = unwrap(item)
    if _status(unwrapped) != "completed":
        return False
    return get_field(unwrapped, "error") in (None, "")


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
        with contextlib.suppress(BaseException):
            await asyncio.wait((task,), timeout=min(grace_s, max(0.01, timeout_s)))
            if task.done():
                task.result()
        raise
    if task in done:
        return task.result() is not False
    await _cancel_and_reap(task, min(grace_s, max(0.01, timeout_s)))
    return False


async def _shielded_cleanup(coro: Any) -> Any:
    """Run a bounded cleanup coroutine to completion even under re-entrant cancel."""
    task: asyncio.Task[Any] = asyncio.create_task(coro)
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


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
        if "no active turn" in msg:
            return True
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


class _LockedMcpServer:
    """Coordinate ``start()`` and ``stop()`` without holding a lock across blocking I/O."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._cond = threading.Condition()
        self._starting = False
        self._started = False
        self._stopped = False
        self._stop_failed = False

    def start(self) -> str:
        with self._cond:
            if self._stopped:
                raise RuntimeError("Codex MCP server stopped before start")
            self._starting = True
        try:
            url = self._inner.start()
        except BaseException:
            with self._cond:
                self._starting = False
                self._cond.notify_all()
            raise
        with self._cond:
            if not self._stopped:
                self._starting = False
                self._started = True
                self._cond.notify_all()
                return url
        stop_failed = True
        try:
            stop_result = self._inner.stop()
            stop_failed = stop_result is False
        except Exception as exc:
            logger.warning(
                "Codex MCP server stop() after interrupted start failed: %s", exc
            )
        finally:
            with self._cond:
                if stop_failed:
                    self._stop_failed = True
                self._starting = False
                self._cond.notify_all()
        raise RuntimeError("Codex MCP server stopped during start")

    def stop(self, timeout_s: float | None = None) -> Any:
        effective_timeout = _CLEANUP_TIMEOUT_S if timeout_s is None else timeout_s
        with self._cond:
            self._stopped = True
            if self._starting:
                self._cond.wait_for(
                    lambda: not self._starting,
                    timeout=max(0.01, float(effective_timeout)),
                )
                if self._starting:
                    return False
            if not self._started:
                return not self._stop_failed
            self._started = False
        try:
            result = self._inner.stop()
        except BaseException:
            with self._cond:
                self._started = True
            raise
        if result is False:
            with self._cond:
                self._started = True
        return result


async def _stop_mcp_server(
    server: Any | None, *, timeout_s: float | None = None
) -> bool:
    if server is None:
        return True
    effective_timeout = _CLEANUP_TIMEOUT_S if timeout_s is None else timeout_s
    stopped: list[Any] = []

    def _run_stop() -> None:
        if isinstance(server, _LockedMcpServer):
            stopped.append(server.stop(timeout_s=effective_timeout))
        else:
            stopped.append(server.stop())

    try:
        if not await _await_bounded(
            asyncio.to_thread(_run_stop), timeout_s=effective_timeout
        ):
            logger.warning(
                "Codex MCP server stop() timed out after %.1fs", effective_timeout
            )
            return False
        if stopped and stopped[0] is False:
            logger.warning("Codex MCP server stop() did not exit cleanly")
            return False
        return True
    except Exception as exc:
        logger.warning("Codex MCP server stop() failed: %s", exc)
        return False


async def _cancel_policy_tools(
    policy_tools: StatelessCodePolicyTools, *, timeout_s: float = _CLEANUP_TIMEOUT_S
) -> bool:
    cancel_fn = getattr(policy_tools, "cancel_active_and_wait", None)
    if cancel_fn is None:
        return True
    cancelled: list[bool] = []

    cancel_call = cancel_fn
    try:
        sig = inspect.signature(cancel_fn)
        if "timeout_s" in sig.parameters or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            cancel_call = lambda: cancel_fn(timeout_s=timeout_s)  # noqa: E731
    except (TypeError, ValueError):
        pass

    async def _run_cancel() -> bool:
        ok = await cancel_and_wait(cancel_call)
        cancelled.append(ok)
        return ok

    try:
        if not await _await_bounded(_run_cancel(), timeout_s=timeout_s):
            if cancelled and cancelled[0] is False:
                logger.warning(
                    "policy_tools.cancel_active_and_wait() did not exit cleanly"
                )
            else:
                logger.warning(
                    "policy_tools.cancel_active_and_wait() timed out after %.1fs",
                    timeout_s,
                )
            return False
        return True
    except Exception as exc:
        logger.warning("policy_tools.cancel_active_and_wait() failed: %s", exc)
        return False


class _CodexTurnError(RuntimeError):
    """Structured Codex turn failure raised to ``run_with_transient_retries``."""

    def __init__(
        self,
        message: str,
        *,
        payload: Any = None,
        extra_payload: Any = None,
        retry_count: int = 0,
        is_capacity: bool = False,
        non_retryable: bool = False,
        cleanup_incomplete: bool = False,
        thread_id: str | None = None,
        turn_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.payload = payload
        self.extra_payload = extra_payload
        self.retry_count = retry_count
        self.is_capacity = is_capacity
        self.non_retryable = non_retryable
        self.cleanup_incomplete = cleanup_incomplete
        self.thread_id = thread_id
        self.turn_id = turn_id


def _is_codex_retryable(exc: Exception) -> bool:
    """Return True when a Codex turn failure is transient and safe to retry."""
    if isinstance(exc, _CodexTurnError):
        if exc.non_retryable:
            return False
        kind, capacity = classify_codex_error(exc.payload, exc.extra_payload, str(exc))
        if kind == "non_retryable":
            return False
        return kind == "transient" or capacity or exc.is_capacity or exc.retry_count > 0
    kind, capacity = classify_codex_error(exc, f"{type(exc).__name__}: {exc}")
    if kind == "non_retryable":
        return False
    return kind == "transient" or capacity


def _is_codex_capacity(exc: Exception) -> bool:
    """Return True when a Codex turn failure is an upstream capacity error."""
    if isinstance(exc, _CodexTurnError):
        if exc.non_retryable:
            return False
        return exc.is_capacity or is_capacity_error(
            exc.payload, exc.extra_payload, str(exc)
        )
    return is_capacity_error(exc, f"{type(exc).__name__}: {exc}")


def _default_turn_timeout_s() -> float:
    raw = os.environ.get("CODEX_TIMEOUT_S")
    if raw:
        try:
            val = float(raw)
        except ValueError:
            val = float("nan")
        if math.isfinite(val) and val > 0:
            return val
        logger.warning(
            "Ignoring invalid CODEX_TIMEOUT_S=%r; using default %.1fs",
            raw,
            DEFAULT_CODEX_TURN_TIMEOUT_S,
        )
    return DEFAULT_CODEX_TURN_TIMEOUT_S


def _execution_state_unknown_detail(payload: Any) -> str:
    if isinstance(payload, Mapping):
        for key in ("detail", "summary", "error", "message"):
            raw = payload.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return "Robot execution state is unknown"


def _build_codex_stop_info(
    *,
    stop_reason: str | None,
    error: str | None,
    cleanup_complete: bool,
    category: str | None = None,
    execution_certain: bool = True,
    process_interrupted: bool = False,
    error_preceded_cancel: bool = False,
) -> dict[str, Any]:
    return build_stop_info(
        reason=stop_reason or "completed",
        category=category,
        detail=error,
        execution_certain=execution_certain,
        cleanup_complete=cleanup_complete,
        process_interrupted=process_interrupted,
        error_preceded_cancel=error_preceded_cancel,
    )


def _attach_interaction_stop_event(
    dashboard_interaction: Any,
    existing_stop_event: asyncio.Event | threading.Event | None,
    *,
    on_cancel: Callable[[], None] | None = None,
    on_interrupt_claimed: Callable[[], None] | None = None,
) -> tuple[asyncio.Event, list[asyncio.Task[None]]]:
    """Wire dashboard interaction and existing stop signals into a unified stop_event."""
    merged = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []

    def _fire_cancel() -> None:
        if not merged.is_set():
            merged.set()
        if on_cancel is not None:
            on_cancel()

    direct_event: asyncio.Event | threading.Event | None = None
    if dashboard_interaction is not None:
        for attr in ("stop_event", "cancel_event"):
            candidate = getattr(dashboard_interaction, attr, None)
            if isinstance(candidate, (asyncio.Event, threading.Event)):
                direct_event = candidate
                break

    def _triggered() -> bool:
        if existing_stop_event is not None and existing_stop_event.is_set():
            return True
        if direct_event is not None and direct_event.is_set():
            return True
        if dashboard_interaction is not None:
            if (
                getattr(dashboard_interaction, "task_finalization_cancelled", False)
                is True
            ):
                return True
            if (
                getattr(dashboard_interaction, "task_replacement_requested", False)
                is True
            ):
                return True
            claim_interrupt = getattr(
                dashboard_interaction, "claim_interrupt_request", None
            )
            if callable(claim_interrupt) and claim_interrupt() is True:
                if on_interrupt_claimed is not None:
                    on_interrupt_claimed()
                return True
        return False

    if _triggered():
        _fire_cancel()
        return merged, tasks

    async def _watch_event(ev: asyncio.Event | threading.Event) -> None:
        try:
            if isinstance(ev, asyncio.Event):
                ev_task = asyncio.create_task(ev.wait())
                merged_task = asyncio.create_task(merged.wait())
                try:
                    done, pending = await asyncio.wait(
                        (ev_task, merged_task),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    if ev_task in done and ev.is_set():
                        _fire_cancel()
                finally:
                    for task in (ev_task, merged_task):
                        if not task.done():
                            task.cancel()
            else:
                while not merged.is_set():
                    if ev.is_set():
                        _fire_cancel()
                        return
                    await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Stop event watcher stopped: %s", exc)

    if existing_stop_event is not None:
        tasks.append(asyncio.create_task(_watch_event(existing_stop_event)))

    if dashboard_interaction is not None:
        if direct_event is not None:
            tasks.append(asyncio.create_task(_watch_event(direct_event)))

        wait_fn = getattr(dashboard_interaction, "wait_for_interaction_change", None)
        raw_version = getattr(dashboard_interaction, "interaction_version", None)
        has_wait = callable(wait_fn) and type(raw_version) is int

        async def _watch_dashboard() -> None:
            version = raw_version if has_wait else 0
            try:
                while not merged.is_set():
                    if _triggered():
                        _fire_cancel()
                        return
                    if (
                        getattr(dashboard_interaction, "planner_activity", None)
                        == "ended"
                    ):
                        return
                    if has_wait:
                        assert callable(wait_fn)
                        try:
                            version = await asyncio.to_thread(wait_fn, version, 0.25)
                        except TypeError:
                            version = await asyncio.to_thread(wait_fn, version)
                    else:
                        await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Dashboard interaction watcher stopped: %s", exc)

        tasks.append(asyncio.create_task(_watch_dashboard()))

    return merged, tasks


@dataclass
class _TurnOutcome:
    """Converged outcome of a single ephemeral Codex turn attempt."""

    needs_reset: bool = False
    cleanup_incomplete: bool = False
    thread_id: str | None = None
    turn_id: str | None = None


async def _execute_ephemeral_turn(
    *,
    codex: Any,
    turn: int,
    next_cell_index: int | None = None,
    gate: _TurnSubmissionGate,
    system_prompt: str,
    turn_inputs: list[Any],
    thread_options: dict[str, Any],
    turn_options: dict[str, Any],
    recorder: _StatelessRecorder,
    attempt_timeout_s: float | None,
    output_file: Any,
    raw_file: Any,
) -> _TurnOutcome:
    """Run one ephemeral Codex thread and interrupt once a valid cell is accepted."""
    loop = asyncio.get_running_loop()
    deadline = (
        loop.time() + attempt_timeout_s
        if attempt_timeout_s is not None
        else float("inf")
    )

    def _remaining() -> float | None:
        if attempt_timeout_s is None:
            return None
        return deadline - loop.time()

    rem0 = _remaining()
    if rem0 is not None and rem0 <= 0:
        raise asyncio.TimeoutError(
            f"Codex stateless turn {turn} timed out before start"
        )

    accept_event = asyncio.Event()
    invalid_exhausted_event = asyncio.Event()

    def _on_accepted() -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(accept_event.set)

    def _on_invalid_exhausted() -> None:
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(invalid_exhausted_event.set)

    gate.open(
        turn,
        next_cell_index=next_cell_index,
        on_accepted=_on_accepted,
        on_invalid_exhausted=_on_invalid_exhausted,
    )

    thread_id: str | None = None
    turn_id: str | None = None
    turn_handle: Any = None
    stream_iter: Any = None
    accept_seen = False
    accepted_confirmed = False
    interrupt_sent = False
    interrupted_after_accept = False
    interrupted_after_invalid_exhausted = False
    turn_finished = False
    terminal_status: str | None = None
    turn_failed_msg: str | None = None
    turn_failed_payload: Any = None
    stream_error: str | None = None
    stream_error_payload: Any = None
    retry_count = 0
    last_retry_error: str | None = None
    last_retry_payload: Any = None
    capacity_fast_aborted = False
    cleanup_incomplete = False
    needs_reset = False
    post_interrupt_timed_out = False
    wall_timed_out = False

    pending_next: asyncio.Task[Any] | None = None
    accept_wait_task: asyncio.Task[Any] | None = None
    invalid_exhausted_wait_task: asyncio.Task[Any] | None = None
    accept_confirm_deadline: float | None = None
    pending_int_deadline: float | None = None
    post_int_deadline: float | None = None

    def _flush_reasoning() -> None:
        if flushed := recorder.flush_reasoning():
            output_file.write(flushed)
            output_file.flush()

    async def _interrupt_once() -> None:
        nonlocal interrupt_sent, cleanup_incomplete
        if not interrupt_sent and turn_handle is not None:
            interrupt_sent = True
            try:
                if not await _safe_interrupt(turn_handle):
                    cleanup_incomplete = True
            except asyncio.CancelledError:
                interrupt_sent = False
                raise

    async def _interrupt_post_accept() -> None:
        nonlocal pending_int_deadline, post_int_deadline, interrupted_after_accept
        if interrupted_after_accept:
            return
        pending_int_deadline = None
        _flush_reasoning()
        await _interrupt_once()
        interrupted_after_accept = True
        post_int_deadline = loop.time() + _POST_INTERRUPT_TIMEOUT_S

    async def _interrupt_invalid_exhausted() -> None:
        nonlocal post_int_deadline, interrupted_after_invalid_exhausted
        if interrupted_after_invalid_exhausted:
            return
        _flush_reasoning()
        await _interrupt_once()
        interrupted_after_invalid_exhausted = True
        post_int_deadline = min(deadline, loop.time() + _POST_INTERRUPT_TIMEOUT_S)

    def _note_accept_seen() -> None:
        nonlocal accept_seen, accept_confirm_deadline
        if accept_seen or accepted_confirmed:
            return
        accept_seen = True
        accept_confirm_deadline = min(deadline, loop.time() + _POST_ACCEPT_ITEM_WAIT_S)

    async def _confirm_accepted() -> None:
        nonlocal accepted_confirmed, accept_confirm_deadline, pending_int_deadline
        if accepted_confirmed:
            return
        accepted_confirmed = True
        accept_confirm_deadline = None
        if recorder.turn_usage_observed or _POST_ACCEPT_USAGE_WAIT_S <= 0:
            await _interrupt_post_accept()
        else:
            pending_int_deadline = min(
                deadline, loop.time() + _POST_ACCEPT_USAGE_WAIT_S
            )

    escaped_exc: Exception | None = None
    try:
        thread = await asyncio.wait_for(
            codex.thread_start(
                ephemeral=True,
                base_instructions=system_prompt,
                developer_instructions="",
                **thread_options,
            ),
            timeout=_remaining(),
        )
        raw_thread_id = (
            get_field(thread, "id")
            or get_field(thread, "thread_id")
            or get_field(thread, "threadId")
        )
        thread_id = str(raw_thread_id) if raw_thread_id is not None else None

        rem1 = _remaining()
        if rem1 is not None and rem1 <= 0:
            raise asyncio.TimeoutError(
                f"Codex stateless turn {turn} timed out after thread_start"
            )

        turn_handle = await asyncio.wait_for(
            thread.turn(turn_inputs, **turn_options),
            timeout=rem1,
        )
        raw_turn_id = (
            get_field(turn_handle, "id")
            or get_field(turn_handle, "turn_id")
            or get_field(turn_handle, "turnId")
        )
        turn_id = str(raw_turn_id) if raw_turn_id is not None else None

        stream_iter = aiter(turn_handle.stream())

        while True:
            if (
                not accepted_confirmed
                and not accept_seen
                and (accept_event.is_set() or gate.accepted_code is not None)
            ):
                _note_accept_seen()
            if (
                not interrupted_after_invalid_exhausted
                and not accepted_confirmed
                and not accept_seen
                and (
                    invalid_exhausted_event.is_set() or gate.invalid_attempts_exhausted
                )
            ):
                await _interrupt_invalid_exhausted()

            if (
                interrupted_after_accept or interrupted_after_invalid_exhausted
            ) and post_int_deadline is not None:
                wait_deadline = post_int_deadline
            elif accepted_confirmed and pending_int_deadline is not None:
                wait_deadline = pending_int_deadline
            elif (
                accept_seen
                and not accepted_confirmed
                and accept_confirm_deadline is not None
            ):
                wait_deadline = accept_confirm_deadline
            else:
                wait_deadline = deadline

            rem = (
                None if wait_deadline == float("inf") else (wait_deadline - loop.time())
            )
            if rem is not None and rem <= 0:
                timed_out_wait = True
            else:
                pending_next = pending_next or asyncio.create_task(
                    stream_iter.__anext__()
                )
                wait_tasks: list[asyncio.Task[Any]] = [pending_next]
                if (
                    not accepted_confirmed
                    and not accept_seen
                    and not interrupted_after_invalid_exhausted
                ):
                    accept_wait_task = accept_wait_task or asyncio.create_task(
                        accept_event.wait()
                    )
                    wait_tasks.append(accept_wait_task)
                    invalid_exhausted_wait_task = (
                        invalid_exhausted_wait_task
                        or asyncio.create_task(invalid_exhausted_event.wait())
                    )
                    wait_tasks.append(invalid_exhausted_wait_task)
                done, _ = await asyncio.wait(
                    wait_tasks,
                    timeout=rem,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if accept_wait_task is not None and accept_wait_task in done:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        accept_wait_task.result()
                    accept_wait_task = None
                    if not accepted_confirmed and gate.accepted_code is not None:
                        _note_accept_seen()
                if (
                    invalid_exhausted_wait_task is not None
                    and invalid_exhausted_wait_task in done
                ):
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        invalid_exhausted_wait_task.result()
                    invalid_exhausted_wait_task = None
                    if (
                        not accepted_confirmed
                        and not accept_seen
                        and gate.invalid_attempts_exhausted
                    ):
                        await _interrupt_invalid_exhausted()
                if pending_next not in done:
                    if done:
                        continue
                    timed_out_wait = True
                else:
                    timed_out_wait = False

            if timed_out_wait:
                accept_confirm_expired = (
                    accept_seen
                    and not accepted_confirmed
                    and accept_confirm_deadline is not None
                )
                if accept_confirm_expired:
                    logger.warning(
                        "Codex did not emit matching item/completed within %.1fs "
                        "after MCP accept; falling back to post-accept interrupt",
                        _POST_ACCEPT_ITEM_WAIT_S,
                    )
                    await _confirm_accepted()
                    continue
                grace_expired = (
                    accepted_confirmed
                    and not interrupted_after_accept
                    and pending_int_deadline is not None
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
                if interrupted_after_invalid_exhausted:
                    needs_reset = True
                    cleanup_incomplete = True
                    logger.warning(
                        "Codex invalid-attempts interrupt timed out after %.1fs",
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
                completed_item = get_field(payload, "item")
                if not accepted_confirmed and gate.accepted_code is not None:
                    if _is_completed_rpent_python_call(
                        completed_item,
                        expected_args=gate.accepted_args,
                    ):
                        item_id = get_field(unwrap(completed_item), "id")
                        if gate.accepted_tool_call_id is None and item_id not in (
                            None,
                            "",
                        ):
                            gate.set_accepted_tool_call_id(str(item_id))
                        await _confirm_accepted()
                    elif _is_matching_rpent_python_call(
                        completed_item,
                        expected_args=gate.accepted_args,
                    ):
                        unwrapped_item = unwrap(completed_item)
                        item_status = _status(unwrapped_item)
                        item_error = get_field(unwrapped_item, "error")
                        stream_error = (
                            "Codex rpent python MCP call failed "
                            f"(status={item_status!r}, error={item_error!r})"
                        )
                        stream_error_payload = payload
                        needs_reset = True
                        await _interrupt_once()
                        accept_confirm_deadline = None
                        interrupted_after_accept = True
                        post_int_deadline = min(
                            deadline, loop.time() + _POST_INTERRUPT_TIMEOUT_S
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
                    last_retry_payload = payload
                    if not accepted_confirmed and is_capacity_error(payload):
                        # Atomically close the submission gate before aborting so no
                        # in-flight MCP submission can sneak in and cause double execution.
                        already_accepted = gate.close()
                        if not already_accepted:
                            capacity_fast_aborted = True
                            needs_reset = True
                            logger.warning(
                                "Codex turn aborting immediately on capacity retry: %s",
                                summary,
                            )
                            await _interrupt_once()
                            break
                        await _confirm_accepted()
            elif method == "turn/completed":
                turn_finished = True
                terminal = get_field(payload, "turn")
                if turn_id is None:
                    raw_tid = get_field(terminal, "id") or get_field(
                        terminal, "turn_id"
                    )
                    if raw_tid is not None:
                        turn_id = str(raw_tid)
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
    except asyncio.CancelledError:
        gate.close()
        if turn_handle is not None and not turn_finished:
            with contextlib.suppress(Exception):
                await _interrupt_once()
            if stream_iter is not None and _CANCEL_DRAIN_TIMEOUT_S > 0:
                drain_deadline = loop.time() + _CANCEL_DRAIN_TIMEOUT_S
                while not turn_finished:
                    drain_rem = drain_deadline - loop.time()
                    if drain_rem <= 0:
                        break
                    pending_next = pending_next or asyncio.create_task(
                        stream_iter.__anext__()
                    )
                    try:
                        done, _ = await asyncio.wait(
                            (pending_next,),
                            timeout=drain_rem,
                        )
                    except asyncio.CancelledError:
                        break
                    if pending_next not in done:
                        break
                    task, pending_next = pending_next, None
                    try:
                        event = task.result()
                    except (StopAsyncIteration, asyncio.CancelledError, Exception):
                        break
                    method = str(get_field(event, "method", ""))
                    payload = get_field(event, "payload")
                    write_jsonl(
                        raw_file, {"method": method, "payload": jsonable(payload)}
                    )
                    if rendered := recorder.observe(event):
                        output_file.write(rendered)
                        output_file.flush()
                    if method == "turn/completed":
                        turn_finished = True
                        break
        raise
    except Exception as exc:
        escaped_exc = exc
    finally:
        gate.close()
        _flush_reasoning()
        if accept_wait_task is not None:
            await _shielded_cleanup(
                _cancel_and_reap(accept_wait_task, _STREAM_CLEANUP_GRACE_S)
            )
        if invalid_exhausted_wait_task is not None:
            await _shielded_cleanup(
                _cancel_and_reap(invalid_exhausted_wait_task, _STREAM_CLEANUP_GRACE_S)
            )
        if pending_next is not None and not await _shielded_cleanup(
            _cancel_and_reap(pending_next, _STREAM_CLEANUP_GRACE_S)
        ):
            cleanup_incomplete = True
            needs_reset = True
        if stream_iter is not None:
            aclose = getattr(stream_iter, "aclose", None)
            if callable(aclose):
                with contextlib.suppress(Exception):
                    await _shielded_cleanup(
                        _await_bounded(aclose(), timeout_s=_STREAM_CLEANUP_GRACE_S)
                    )
        if not interrupt_sent and not turn_finished and turn_handle is not None:
            with contextlib.suppress(Exception):
                await _shielded_cleanup(_interrupt_once())

    if escaped_exc is not None:
        if cleanup_incomplete:
            if isinstance(escaped_exc, _CodexTurnError):
                escaped_exc.cleanup_incomplete = True
                if gate.accepted_code is not None:
                    escaped_exc.non_retryable = True
                raise escaped_exc
            raise _CodexTurnError(
                str(escaped_exc),
                payload=escaped_exc,
                non_retryable=gate.accepted_code is not None,
                cleanup_incomplete=True,
                thread_id=thread_id,
                turn_id=turn_id,
            ) from escaped_exc
        raise escaped_exc

    has_accepted = gate.accepted_code is not None

    if wall_timed_out:
        if has_accepted:
            raise _CodexTurnError(
                f"Codex stateless turn {turn} timed out after cell acceptance "
                "(lacked confirmed terminal state)",
                non_retryable=True,
                cleanup_incomplete=True,
                thread_id=thread_id,
                turn_id=turn_id,
            )
        retry_suffix = (
            f" (retries={retry_count}, last_retry={last_retry_error})"
            if retry_count > 0 or last_retry_error
            else ""
        )
        raise asyncio.TimeoutError(
            f"Codex stateless turn {turn} timed out"
            + (
                f" after {attempt_timeout_s:g}s"
                if attempt_timeout_s is not None
                else ""
            )
            + retry_suffix
        )

    if capacity_fast_aborted and not has_accepted:
        msg = (
            f"Codex turn aborted on upstream capacity retry "
            f"(retries={retry_count}, last_retry={last_retry_error})"
        )
        raise _CodexTurnError(
            msg,
            payload=last_retry_payload,
            retry_count=retry_count,
            is_capacity=True,
            cleanup_incomplete=cleanup_incomplete,
            thread_id=thread_id,
            turn_id=turn_id,
        )

    if post_interrupt_timed_out:
        raise _CodexTurnError(
            f"Codex post-accept interrupt timed out after {_POST_INTERRUPT_TIMEOUT_S:g}s",
            non_retryable=True,
            cleanup_incomplete=True,
            thread_id=thread_id,
            turn_id=turn_id,
        )

    if not turn_finished:
        if interrupted_after_invalid_exhausted or gate.invalid_attempts_exhausted:
            return _TurnOutcome(
                needs_reset=needs_reset,
                cleanup_incomplete=cleanup_incomplete,
                thread_id=thread_id,
                turn_id=turn_id,
            )
        if has_accepted:
            raise _CodexTurnError(
                "Codex turn stream ended without turn/completed after cell acceptance "
                "(lacked confirmed terminal state)",
                non_retryable=True,
                cleanup_incomplete=cleanup_incomplete,
                thread_id=thread_id,
                turn_id=turn_id,
            )
        raise openai_codex.TransportClosedError(
            "Codex turn stream ended without turn/completed"
        )

    err_msg = turn_failed_msg or stream_error or recorder.error
    if err_msg is not None:
        raise _CodexTurnError(
            err_msg,
            payload=turn_failed_payload,
            extra_payload=stream_error_payload,
            retry_count=retry_count,
            non_retryable=has_accepted,
            cleanup_incomplete=cleanup_incomplete,
            thread_id=thread_id,
            turn_id=turn_id,
        )

    if terminal_status == "interrupted" and not interrupt_sent and not has_accepted:
        raise _CodexTurnError(
            "Codex turn was unexpectedly interrupted",
            retry_count=retry_count,
            cleanup_incomplete=cleanup_incomplete,
            thread_id=thread_id,
            turn_id=turn_id,
        )

    if terminal_status not in {"completed", "interrupted"}:
        raise _CodexTurnError(
            f"Codex turn ended with unexpected status {terminal_status!r}",
            non_retryable=True,
            cleanup_incomplete=cleanup_incomplete,
            thread_id=thread_id,
            turn_id=turn_id,
        )

    if has_accepted and not accepted_confirmed:
        raise _CodexTurnError(
            "Codex accepted code lacked confirmed terminal state",
            non_retryable=True,
            cleanup_incomplete=cleanup_incomplete,
            thread_id=thread_id,
            turn_id=turn_id,
        )

    return _TurnOutcome(
        needs_reset=needs_reset,
        cleanup_incomplete=cleanup_incomplete,
        thread_id=thread_id,
        turn_id=turn_id,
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
    timeout_s: float | None = None,
    turn_timeout_s: float | None = None,
    retry_budget: RetryBudget | None = None,
    context_window: int | None = None,
    no_images: bool = False,
    output_path: Path | None = None,
    trace_root: Path | None = None,
    code_timeout_s: float = _DEFAULT_CODE_TIMEOUT_S,
    max_no_code_retries: int = _DEFAULT_MAX_NO_CODE_RETRIES,
    retry_backoffs_s: Sequence[float] | None = None,
    finalize_trace: bool = True,
    dashboard_interaction: Any = None,
    input_queue: Any = None,
    fail_closed: bool = False,
    cancellation: PlannerCancellation | None = None,
) -> PlannerResult:
    """Run a stateless multi-turn Codex loop with Submit-then-Execute decoupling.

    Each turn collects a fresh observation snapshot, renders a deterministic
    history-first prompt, starts an ephemeral Codex thread connected to a
    submission-only MCP server, interrupts the turn as soon as one valid Python
    cell is accepted, and executes that cell on the host only after the Codex
    turn converges.
    """
    started_at = time.monotonic()
    if max_turns < 1:
        raise ValueError("max_turns must be positive")
    if timeout_s is not None:
        timeout_val = float(timeout_s)
        if not math.isfinite(timeout_val) or timeout_val <= 0:
            raise ValueError(f"timeout_s must be finite and > 0, got {timeout_s!r}")
    if turn_timeout_s is not None:
        turn_timeout_val = float(turn_timeout_s)
        if not math.isfinite(turn_timeout_val) or turn_timeout_val <= 0:
            raise ValueError(
                f"turn_timeout_s must be finite and > 0, got {turn_timeout_s!r}"
            )
    if context_window is not None and (
        isinstance(context_window, bool)
        or not isinstance(context_window, int)
        or context_window < 1
    ):
        raise ValueError(
            f"context_window must be a positive integer, got {context_window!r}"
        )
    output_dir_path = Path(output_dir)
    if isinstance(toolkit, CodePolicyTools) and not isinstance(
        toolkit, StatelessCodePolicyTools
    ):
        raise TypeError(
            "Stateless Codex planner requires StatelessCodePolicyTools or a raw "
            "robot Toolkit, not CodePolicyTools"
        )
    _reject_host_mcp_servers(cwd if cwd is not None else tempfile.gettempdir())
    owns_policy_tools = not isinstance(toolkit, StatelessCodePolicyTools)
    policy_tools: StatelessCodePolicyTools | None = None
    gate: _TurnSubmissionGate | None = None
    merged_stop_event: asyncio.Event | None = None
    watcher_tasks: list[asyncio.Task[Any]] = []
    cancel_stack = contextlib.ExitStack()
    input_queue_stop = threading.Event()
    input_queue_thread: threading.Thread | None = None
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    server: Any | None = None
    codex: Any | None = None
    config: Any | None = None
    capture_state: Any = None
    cell_callback_set = False
    policy_cancel_ok = True
    capture_stats: dict[str, Any] | None = None
    execution_uncertain = False
    cleanup_incomplete = False
    cell_worker_unreaped = False
    process_interrupted = False
    error_preceded_cancel = False
    setup_complete = False

    async def _reset_runtime(*, fail_closed_reset: bool = True) -> None:
        nonlocal codex, server, config, cleanup_incomplete
        codex_close_failed = False
        server_stop_failed = False
        if codex is not None:
            codex_handle = codex
            codex = None
            if not await _close_codex(codex_handle):
                cleanup_incomplete = True
                codex_close_failed = True
        if server is not None:
            server_handle = server
            server = None
            if not await _stop_mcp_server(server_handle):
                cleanup_incomplete = True
                server_stop_failed = True
        if not codex_close_failed and not server_stop_failed:
            config = None
        if fail_closed_reset:
            if codex_close_failed:
                raise _CodexTurnError(
                    "Codex runtime failed to close cleanly during runtime reset",
                    non_retryable=True,
                    cleanup_incomplete=True,
                )
            if server_stop_failed:
                raise _CodexTurnError(
                    "Codex MCP server failed to stop cleanly during runtime reset",
                    non_retryable=True,
                    cleanup_incomplete=True,
                )

    try:
        policy_tools = (
            toolkit
            if isinstance(toolkit, StatelessCodePolicyTools)
            else StatelessCodePolicyTools(
                toolkit,
                output_dir=output_dir_path,
                timeout_s=code_timeout_s,
                include_images=not no_images,
            )
        )
        artifacts = AgentArtifacts(
            "codex_stateless",
            output_path,
            directory=output_dir_path if output_path is None else None,
        )
        effective_system_prompt = adapt_stateless_system_prompt(
            system_prompt, transport="codex"
        )
        stateless_artifacts = StatelessArtifacts(output_dir_path)
        stateless_artifacts.save_system_prompt(effective_system_prompt)

        gate = _TurnSubmissionGate(artifacts=stateless_artifacts)
        submission_toolkit = _SubmissionMcpToolkit(gate)
        history = HistoryStore()
        recorder = _StatelessRecorder(
            dashboard_events=dashboard_events,
            tool_calls_getter=lambda: sum(
                len(record.calls) for record in history.records
            ),
        )
        collector = ObservationCollector(
            toolkit,
            no_images=no_images,
            policy_tools=policy_tools,
            include_pixel_source=True,
        )

        if retry_budget is not None:
            budget = retry_budget
        else:
            raw_turn_timeout = (
                float(turn_timeout_s)
                if turn_timeout_s is not None
                else _default_turn_timeout_s()
            )
            wall_timeout = float(timeout_s) if timeout_s is not None else None
            effective_turn_timeout = (
                min(raw_turn_timeout, wall_timeout)
                if wall_timeout is not None
                else raw_turn_timeout
            )
            backoffs = (
                tuple(retry_backoffs_s)
                if retry_backoffs_s is not None
                else DEFAULT_RETRY_BACKOFFS_S
            )
            budget = RetryBudget(
                turn_timeout_s=effective_turn_timeout,
                wall_timeout_s=wall_timeout,
                backoffs_s=backoffs,
                capacity_backoffs_s=backoffs,
                started=started_at,
            )
        loop = asyncio.get_running_loop()
        active_task: asyncio.Task[Any] | None = None
        merged_stop_event: asyncio.Event | None = None

        def _cancel_on_loop() -> None:
            nonlocal process_interrupted
            input_queue_stop.set()
            if merged_stop_event is not None and not merged_stop_event.is_set():
                merged_stop_event.set()
            if active_task is not None and not active_task.done():
                process_interrupted = True
                active_task.cancel()

        def _trigger_cancel() -> None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_cancel_on_loop)

        interrupt_claimed = False
        if dashboard_interaction is not None:
            set_activity = getattr(dashboard_interaction, "set_planner_activity", None)
            if callable(set_activity):
                with contextlib.suppress(Exception):
                    set_activity("busy", accepting_input=False)

        def _mark_interrupt_claimed() -> None:
            nonlocal interrupt_claimed
            interrupt_claimed = True

        merged_stop_event, watcher_tasks = _attach_interaction_stop_event(
            dashboard_interaction,
            budget.stop_event,
            on_cancel=_cancel_on_loop,
            on_interrupt_claimed=_mark_interrupt_claimed,
        )
        budget = replace(budget, stop_event=merged_stop_event)
        if cancellation is not None:
            if cancellation.requested:
                _cancel_on_loop()
            else:
                cancel_stack.enter_context(cancellation.bind(_trigger_cancel))

        if input_queue is not None and not merged_stop_event.is_set():

            def _watch_input_queue() -> None:
                while not input_queue_stop.is_set():
                    try:
                        item = input_queue.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    except Exception:
                        return
                    if item is None or (
                        isinstance(item, str)
                        and item.strip().lower().startswith("/interrupt")
                    ):
                        _trigger_cancel()
                        return
                    warning_msg = (
                        "Stateless Codex mode does not support follow-up input; "
                        "ignoring message."
                    )
                    logger.warning(warning_msg)
                    if dashboard_events is not None:
                        with contextlib.suppress(Exception):
                            dashboard_events.emit(
                                TranscriptEvent(
                                    {"type": "text", "text": f"[warning] {warning_msg}"}
                                )
                            )

            input_queue_thread = threading.Thread(
                target=_watch_input_queue,
                name="rpent-codex-input-queue-watcher",
                daemon=True,
            )
            input_queue_thread.start()

        async def _cancel_active_policy_tools() -> None:
            nonlocal cleanup_incomplete
            if policy_tools is not None and not await _cancel_policy_tools(
                policy_tools
            ):
                cleanup_incomplete = True

        async def _run_cancellable(
            coro: Any, *, on_cancel: Callable[[], Any] | None = None
        ) -> Any:
            nonlocal active_task, process_interrupted, cleanup_incomplete
            if merged_stop_event.is_set():
                if inspect.iscoroutine(coro):
                    coro.close()
                raise asyncio.CancelledError
            task: asyncio.Task[Any] = asyncio.create_task(coro)
            active_task = task
            try:
                if merged_stop_event.is_set():
                    process_interrupted = True
                    task.cancel()
                return await task
            except asyncio.CancelledError:
                process_interrupted = True
                if on_cancel is not None:
                    with contextlib.suppress(Exception):
                        maybe_awaitable = on_cancel()
                        if inspect.isawaitable(maybe_awaitable):
                            if not inspect.iscoroutine(maybe_awaitable):

                                async def _run_awaitable(
                                    awaitable: Any = maybe_awaitable,
                                ) -> Any:
                                    return await awaitable

                                maybe_awaitable = _run_awaitable()
                            await _shielded_cleanup(maybe_awaitable)
                if not task.done():
                    if not await _shielded_cleanup(
                        _cancel_and_reap(task, _CLEANUP_TIMEOUT_S)
                    ):
                        cleanup_incomplete = True
                raise
            finally:
                if active_task is task:
                    active_task = None

        retry_stats = RetryStats()

        if cwd is None:
            temp_dir = tempfile.TemporaryDirectory(prefix="rpent_stateless_codex_")
            effective_cwd = temp_dir.name
            effective_thread_options = {**thread_options, "cwd": effective_cwd}
            effective_turn_options = {**turn_options, "cwd": effective_cwd}
        else:
            effective_cwd = cwd
            effective_thread_options = dict(thread_options)
            effective_thread_options.setdefault("cwd", effective_cwd)
            effective_turn_options = dict(turn_options)
            effective_turn_options.setdefault("cwd", effective_cwd)

        model = effective_thread_options.get("model") or effective_turn_options.get(
            "model"
        )

        turn = 0
        cells_executed = 0
        no_code_retries = 0
        extra_instruction: str | None = None
        error: str | None = None
        stop_reason: str | None = None
        stop_category: str | None = None
        finish_result: dict[str, Any] | None = None
        try:
            capture_state = policy_tools.state
        except RuntimeError:
            capture_state = None

        async def _ensure_runtime() -> Any:
            nonlocal codex, server, config, cleanup_incomplete
            if server is None or config is None:
                if server is None:
                    new_server = _LockedMcpServer(HttpMcpServer(submission_toolkit))
                    server = new_server
                    try:
                        mcp_url = await asyncio.to_thread(new_server.start)
                        new_config = build_stateless_codex_config(
                            mcp_url=mcp_url,
                            base_url=base_url,
                            api_key=api_key,
                            cwd=effective_cwd,
                            sandbox=sandbox,
                            trace_root=trace_root,
                            model=model,
                            output_dir=output_dir_path,
                        )
                    except BaseException:
                        config = None
                        if not await _stop_mcp_server(new_server):
                            cleanup_incomplete = True
                        elif server is new_server:
                            server = None
                        raise
                    config = new_config
                else:
                    raise RuntimeError(
                        "Codex runtime is not initialized cleanly "
                        "(MCP server active without config)"
                    )
            if codex is None:
                codex = openai_codex.AsyncCodex(config)
            return codex

        turn_saved = True
        turn_started = time.monotonic()
        current_prompt_text: str | None = None
        saved_images: list[str] = []

        def _save_turn(
            turn_num: int,
            *,
            stop_reason: str,
            request_text: str | None = None,
            thread_id: str | None = None,
            turn_id: str | None = None,
            submission_attempts: list[dict[str, Any]] | None = None,
            usage: dict[str, int] | None = None,
            elapsed_s: float | None = None,
            error: str | None = None,
            include_error: bool = False,
            images: Sequence[str] | None = None,
            extra: Mapping[str, Any] | None = None,
        ) -> None:
            nonlocal turn_saved
            payload: dict[str, Any] = {
                "turn": turn_num,
                "request_text": request_text,
                "images": (list(images) if images is not None else list(saved_images)),
                "thread_id": thread_id,
                "turn_id": turn_id,
                "submission_attempts": (
                    list(submission_attempts) if submission_attempts is not None else []
                ),
                "usage": (
                    dict(usage)
                    if usage is not None
                    else {
                        "input_tokens": 0,
                        "cached_input_tokens": 0,
                        "output_tokens": 0,
                        "reasoning_output_tokens": 0,
                    }
                ),
                "elapsed_s": (
                    elapsed_s
                    if elapsed_s is not None
                    else round(time.monotonic() - turn_started, 4)
                ),
                "stop_reason": stop_reason,
            }
            if error is not None or include_error:
                payload["error"] = error
            if extra:
                payload.update(extra)
            stateless_artifacts.save_turn(turn_num, payload)
            turn_saved = True

        policy_tools.set_cell_callback(history.append_cell)
        cell_callback_set = True
        with (
            artifacts.output_path.open("w", encoding="utf-8") as output_file,
            artifacts.raw_stream_path.open("w", encoding="utf-8") as raw_file,
        ):
            setup_complete = True
            startup_wall_exhausted = False
            if not budget.is_stopped():
                startup_timeout_s, startup_wall_detail = (
                    budget.compute_attempt_timeout_s(turn=1, attempt_index=1)
                )
                if startup_wall_detail is not None:
                    stop_reason = "wall_budget_exhausted"
                    error = startup_wall_detail
                    _save_turn(
                        1,
                        stop_reason=stop_reason,
                        elapsed_s=0.0,
                        error=error,
                        include_error=True,
                    )
                    startup_wall_exhausted = True
                else:
                    try:
                        await _run_cancellable(
                            asyncio.wait_for(
                                _ensure_runtime(), timeout=startup_timeout_s
                            )
                            if startup_timeout_s is not None
                            else _ensure_runtime()
                        )
                    except (asyncio.TimeoutError, TimeoutError):
                        remaining_wall = budget.remaining_wall_s()
                        wall_exhausted = (
                            remaining_wall is not None
                            and remaining_wall <= budget.min_attempt_budget_s
                        )
                        if wall_exhausted:
                            assert budget.wall_timeout_s is not None
                            stop_reason = "wall_budget_exhausted"
                            error = (
                                f"wall-clock budget exhausted ({budget.wall_timeout_s:g}s) "
                                "during Codex runtime startup"
                            )
                        else:
                            stop_reason = "planner_error"
                            error_preceded_cancel = True
                            error = (
                                f"Codex runtime startup timed out after "
                                f"{startup_timeout_s:g}s"
                                if startup_timeout_s is not None
                                else "Codex runtime startup timed out"
                            )
                        _save_turn(
                            1,
                            stop_reason=stop_reason,
                            error=error,
                            include_error=True,
                        )
                        startup_wall_exhausted = True
            if not startup_wall_exhausted:
                while cells_executed < max_turns:
                    saved_images = []
                    if budget.is_stopped() or (
                        dashboard_interaction is not None
                        and (
                            getattr(
                                dashboard_interaction,
                                "task_replacement_requested",
                                False,
                            )
                            is True
                            or getattr(
                                dashboard_interaction,
                                "task_finalization_cancelled",
                                False,
                            )
                            is True
                        )
                    ):
                        process_interrupted = True
                        stop_reason = "cancelled"
                        error = None
                        break

                    _, pre_wall_detail = budget.compute_attempt_timeout_s(
                        turn=turn + 1, attempt_index=1
                    )
                    if pre_wall_detail is not None:
                        stop_reason = "wall_budget_exhausted"
                        error = pre_wall_detail
                        _save_turn(
                            turn + 1,
                            stop_reason=stop_reason,
                            elapsed_s=0.0,
                            error=error,
                            include_error=True,
                        )
                        break

                    turn += 1
                    turn_started = time.monotonic()
                    turn_saved = False
                    current_prompt_text = None
                    recorder.begin_turn()
                    gate.reset()
                    remaining_wall = budget.remaining_wall_s()
                    if remaining_wall is not None and remaining_wall <= 0:
                        assert budget.wall_timeout_s is not None
                        stop_reason = "wall_budget_exhausted"
                        error = (
                            f"wall-clock budget exhausted ({budget.wall_timeout_s:g}s) "
                            f"before turn {turn} observation collection"
                        )
                        _save_turn(
                            turn,
                            stop_reason=stop_reason,
                            error=error,
                            include_error=True,
                        )
                        break
                    obs_wall_cm = (
                        AsyncTimeout(remaining_wall)
                        if remaining_wall is not None
                        else None
                    )

                    async def _collect_observation() -> Any:
                        if obs_wall_cm is None:
                            return await asyncio.to_thread(collector.collect)
                        async with obs_wall_cm:
                            return await asyncio.to_thread(collector.collect)

                    try:
                        snapshot = await _run_cancellable(
                            _collect_observation(),
                            on_cancel=_cancel_active_policy_tools,
                        )
                    except (asyncio.TimeoutError, TimeoutError):
                        if obs_wall_cm is None or not obs_wall_cm.expired():
                            raise
                        await _cancel_active_policy_tools()
                        if budget.is_stopped() or (
                            merged_stop_event is not None and merged_stop_event.is_set()
                        ):
                            raise asyncio.CancelledError from None
                        stop_reason = "wall_budget_exhausted"
                        error = (
                            f"wall-clock budget exhausted ({budget.wall_timeout_s:g}s) "
                            f"during turn {turn} observation collection"
                        )
                        _save_turn(
                            turn,
                            stop_reason=stop_reason,
                            error=error,
                            include_error=True,
                        )
                        break
                    if getattr(snapshot, "execution_uncertain", False) is True:
                        execution_uncertain = True
                    if getattr(snapshot, "cancelled", False) is True:
                        process_interrupted = True
                        stop_reason = "cancelled"
                        error = None
                        _save_turn(turn, stop_reason=stop_reason)
                        break
                    native_finish = getattr(snapshot, "native_finish", None)
                    if native_finish is not None:
                        raw_native_stop = getattr(snapshot, "native_stop_reason", None)
                        stop_reason = (
                            raw_native_stop
                            if isinstance(raw_native_stop, str) and raw_native_stop
                            else "native_task_success"
                        )
                        if stop_reason == "execution_state_unknown":
                            error_preceded_cancel = True
                            finish_result = None
                            error = _execution_state_unknown_detail(native_finish)
                        else:
                            finish_result = native_finish
                        _save_turn(
                            turn,
                            stop_reason=stop_reason,
                            error=error,
                            extra={"finish_result": finish_result},
                        )
                        break
                    if getattr(snapshot, "is_error", False) is True:
                        error_preceded_cancel = True
                        stop_reason = "host_error"
                        error = getattr(snapshot, "error", None)
                        _save_turn(
                            turn,
                            stop_reason=stop_reason,
                            error=error,
                            include_error=True,
                        )
                        break
                    prompt_text: str | None = None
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
                            context_window=(
                                DEFAULT_MAX_INPUT_TOKENS
                                if context_window is None
                                else context_window
                            ),
                            system_prompt=effective_system_prompt,
                            extra_instruction=extra_instruction,
                            fail_closed=fail_closed,
                        )
                    except ContextBudgetExceededError as exc:
                        stop_reason = "token_window_exceeded"
                        error = str(exc)
                        _save_turn(
                            turn,
                            stop_reason=stop_reason,
                            error=error,
                            include_error=True,
                        )
                        break

                    turn_inputs: list[Any] = [openai_codex.TextInput(text=prompt_text)]
                    current_prompt_text = prompt_text
                    if snapshot.images and not no_images:
                        saved_images = [
                            str(path)
                            for path in stateless_artifacts.save_input_images(
                                turn, snapshot.images
                            )
                        ]
                        for img in snapshot.images:
                            if img.label:
                                turn_inputs.append(
                                    openai_codex.TextInput(text=img.label)
                                )
                            b64 = base64.b64encode(_image_bytes(img)).decode("ascii")
                            turn_inputs.append(
                                openai_codex.ImageInput(
                                    url=f"data:{img.media_type};base64,{b64}"
                                )
                            )

                    async def _run_attempt(
                        attempt_timeout_s: float | None,
                    ) -> _TurnOutcome:
                        recorder.begin_attempt()
                        active_codex = await _ensure_runtime()
                        return await _execute_ephemeral_turn(
                            codex=active_codex,
                            turn=turn,
                            next_cell_index=len(history.records) + 1,
                            gate=gate,
                            system_prompt=effective_system_prompt,
                            turn_inputs=turn_inputs,
                            thread_options=effective_thread_options,
                            turn_options=effective_turn_options,
                            recorder=recorder,
                            attempt_timeout_s=attempt_timeout_s,
                            output_file=output_file,
                            raw_file=raw_file,
                        )

                    async def _on_retry(
                        exc: Exception, attempt: int, backoff_s: float
                    ) -> None:
                        del exc, attempt, backoff_s
                        await _reset_runtime()

                    outcome: _TurnOutcome | None = None
                    try:
                        outcome = await _run_cancellable(
                            run_with_transient_retries(
                                _run_attempt,
                                budget=budget,
                                stats=retry_stats,
                                turn=turn,
                                can_retry=lambda: gate.accepted_code is None,
                                is_retryable=_is_codex_retryable,
                                is_capacity_error=_is_codex_capacity,
                                on_retry=_on_retry,
                                enforce_outer_timeout=False,
                                has_executed_cells=lambda: len(history.records) > 0,
                            )
                        )
                    except WallBudgetExhaustedError as exc:
                        stop_reason = exc.stop_reason
                        if exc.retry_blocked:
                            error_preceded_cancel = True
                            cause = exc.__cause__
                            if cause is not None:
                                cause_text = (
                                    str(cause)
                                    if isinstance(cause, _CodexTurnError)
                                    else f"{type(cause).__name__}: {cause}"
                                )
                                error = f"{exc.detail} (last error: {cause_text})"
                            else:
                                error = exc.detail
                        else:
                            error = exc.detail
                        _save_turn(
                            turn,
                            request_text=prompt_text,
                            submission_attempts=gate.submission_attempts,
                            usage=recorder.turn_usage_dict,
                            stop_reason=stop_reason,
                            error=error,
                            include_error=True,
                        )
                        break
                    except Exception as exc:
                        if isinstance(exc, _CodexTurnError) and exc.cleanup_incomplete:
                            cleanup_incomplete = True
                        error_preceded_cancel = True
                        stop_reason = "planner_error"
                        error = (
                            str(exc)
                            if isinstance(exc, _CodexTurnError)
                            else f"{type(exc).__name__}: {exc}"
                        )
                        _save_turn(
                            turn,
                            request_text=prompt_text,
                            thread_id=(
                                exc.thread_id
                                if isinstance(exc, _CodexTurnError)
                                else None
                            ),
                            turn_id=(
                                exc.turn_id
                                if isinstance(exc, _CodexTurnError)
                                else None
                            ),
                            submission_attempts=gate.submission_attempts,
                            usage=recorder.turn_usage_dict,
                            stop_reason=stop_reason,
                            error=error,
                            include_error=True,
                        )
                        break

                    assert outcome is not None
                    if outcome.cleanup_incomplete:
                        cleanup_incomplete = True
                    if outcome.needs_reset:
                        try:
                            await _reset_runtime()
                        except Exception as exc:
                            cleanup_incomplete = True
                            error_preceded_cancel = True
                            stop_reason = "planner_error"
                            error = (
                                str(exc)
                                if isinstance(exc, _CodexTurnError)
                                else f"{type(exc).__name__}: {exc}"
                            )
                            _save_turn(
                                turn,
                                request_text=prompt_text,
                                thread_id=outcome.thread_id,
                                turn_id=outcome.turn_id,
                                submission_attempts=gate.submission_attempts,
                                usage=recorder.turn_usage_dict,
                                stop_reason=stop_reason,
                                error=error,
                                include_error=True,
                            )
                            break

                    accepted_code = gate.accepted_code
                    if accepted_code is not None:
                        cell_worker_done = threading.Event()

                        def _run_cell() -> ToolResult:
                            try:
                                return policy_tools.execute_tool(
                                    "python",
                                    {"code": accepted_code},
                                )
                            finally:
                                cell_worker_done.set()

                        async def _cancel_cell_execution() -> None:
                            nonlocal cleanup_incomplete, cell_worker_unreaped
                            nonlocal execution_uncertain
                            cancel_ok = await _cancel_policy_tools(policy_tools)
                            if not cancel_ok:
                                cleanup_incomplete = True
                            if not cell_worker_done.is_set():
                                await asyncio.to_thread(
                                    cell_worker_done.wait, _CLEANUP_TIMEOUT_S
                                )
                            if not cell_worker_done.is_set() or not cancel_ok:
                                cleanup_incomplete = True
                                cell_worker_unreaped = True
                                execution_uncertain = True

                        remaining_wall = budget.remaining_wall_s()
                        if remaining_wall is not None and remaining_wall <= 0:
                            assert budget.wall_timeout_s is not None
                            stop_reason = "wall_budget_exhausted"
                            error = (
                                f"wall-clock budget exhausted ({budget.wall_timeout_s:g}s) "
                                f"before turn {turn} cell execution"
                            )
                            _save_turn(
                                turn,
                                request_text=prompt_text,
                                thread_id=outcome.thread_id,
                                turn_id=outcome.turn_id,
                                submission_attempts=gate.submission_attempts,
                                usage=recorder.turn_usage_dict,
                                stop_reason=stop_reason,
                                error=error,
                                include_error=True,
                            )
                            break
                        policy_tools.begin_turn(turn)
                        cell_wall_cm = (
                            AsyncTimeout(remaining_wall)
                            if remaining_wall is not None
                            else None
                        )

                        async def _execute_cell() -> ToolResult:
                            if cell_wall_cm is None:
                                return await asyncio.to_thread(_run_cell)
                            async with cell_wall_cm:
                                return await asyncio.to_thread(_run_cell)

                        try:
                            cell_result = await _run_cancellable(
                                _execute_cell(),
                                on_cancel=_cancel_cell_execution,
                            )
                        except (asyncio.TimeoutError, TimeoutError):
                            if cell_wall_cm is None or not cell_wall_cm.expired():
                                raise
                            await _cancel_cell_execution()
                            if budget.is_stopped() or (
                                merged_stop_event is not None
                                and merged_stop_event.is_set()
                            ):
                                raise asyncio.CancelledError from None
                            stop_reason = "wall_budget_exhausted"
                            error = (
                                f"wall-clock budget exhausted ({budget.wall_timeout_s:g}s) "
                                f"during turn {turn} cell execution"
                            )
                            _save_turn(
                                turn,
                                request_text=prompt_text,
                                thread_id=outcome.thread_id,
                                turn_id=outcome.turn_id,
                                submission_attempts=gate.submission_attempts,
                                usage=recorder.turn_usage_dict,
                                stop_reason=stop_reason,
                                error=error,
                                include_error=True,
                            )
                            break
                        cells_executed += policy_tools.cells_in_turn
                        if getattr(cell_result, "execution_uncertain", False) is True:
                            execution_uncertain = True
                        cell_data = (
                            cell_result.data
                            if isinstance(getattr(cell_result, "data", None), Mapping)
                            else {}
                        )
                        cell_code = cell_data.get("code")
                        cell_stop_source = cell_data.get("stop_source") or getattr(
                            policy_tools.last_cell_record, "stop_source", None
                        )
                        cell_is_cancelled = cell_code == "tool_cancelled" or (
                            cell_data.get("interrupted") is True
                            and (
                                cell_stop_source == "external"
                                or cell_code in {"tool_cancelled", "cancelled"}
                                or budget.is_stopped()
                            )
                        )
                        finish_stop_reason: str | None = None
                        if policy_tools.finish_result is not None:
                            raw_finish_stop = policy_tools.finish_result.get(
                                "stop_reason"
                            )
                            finish_stop_reason = (
                                raw_finish_stop
                                if isinstance(raw_finish_stop, str) and raw_finish_stop
                                else "finish"
                            )
                        cell_is_error = finish_stop_reason is None and bool(
                            getattr(cell_result, "is_error", False)
                        )
                        cell_error_msg: str | None = None
                        if cell_is_error:
                            raw_err = getattr(cell_result, "error", None)
                            if raw_err is None:
                                raw_err = cell_data.get("error")
                            cell_error_msg = str(
                                raw_err or "python tool execution failed"
                            )

                        last_record = policy_tools.last_cell_record
                        cell_summary = (
                            {
                                "cell_id": last_record.cell_id,
                                "stop_reason": last_record.stop_reason,
                                "calls_count": len(last_record.calls),
                                "elapsed_s": round(float(last_record.elapsed_s), 4),
                                "error": last_record.error,
                                "finished": last_record.finished,
                            }
                            if last_record is not None
                            else None
                        )

                        if cell_is_cancelled:
                            turn_stop_reason = "cancelled"
                        elif finish_stop_reason is not None:
                            turn_stop_reason = finish_stop_reason
                        elif cell_is_error:
                            turn_stop_reason = "host_error"
                        else:
                            turn_stop_reason = "cell_executed"

                        unknown_state_detail = (
                            _execution_state_unknown_detail(policy_tools.finish_result)
                            if finish_stop_reason == "execution_state_unknown"
                            else None
                        )
                        turn_extra: dict[str, Any] = {
                            "cell_id": gate.cell_id,
                            "cell": cell_summary,
                        }
                        if gate.accepted_tool_call_id is not None:
                            turn_extra["tool_call_id"] = gate.accepted_tool_call_id
                        _save_turn(
                            turn,
                            request_text=prompt_text,
                            thread_id=outcome.thread_id,
                            turn_id=outcome.turn_id,
                            submission_attempts=gate.submission_attempts,
                            usage=recorder.turn_usage_dict,
                            stop_reason=turn_stop_reason,
                            error=(
                                cell_error_msg
                                if cell_error_msg is not None
                                else unknown_state_detail
                            ),
                            extra=turn_extra,
                        )

                        if cell_is_cancelled:
                            process_interrupted = True
                            stop_reason = "cancelled"
                            error = None
                            break
                        if finish_stop_reason is not None:
                            if finish_stop_reason == "execution_state_unknown":
                                error_preceded_cancel = True
                                error = unknown_state_detail
                            stop_reason = finish_stop_reason
                            break
                        if cell_is_error:
                            error_preceded_cancel = True
                            stop_reason = "host_error"
                            error = cell_error_msg
                            break
                        no_code_retries = 0
                        extra_instruction = None
                    else:
                        if gate.invalid_attempts_exhausted:
                            error_preceded_cancel = True
                            stop_reason = "model_returned_without_code"
                            stop_category = "error"
                            error = (
                                f"Model exhausted {len(gate.submission_attempts)} invalid "
                                "python submission attempts without producing valid code"
                            )
                            _save_turn(
                                turn,
                                request_text=prompt_text,
                                thread_id=outcome.thread_id,
                                turn_id=outcome.turn_id,
                                submission_attempts=gate.submission_attempts,
                                usage=recorder.turn_usage_dict,
                                stop_reason=stop_reason,
                                error=error,
                                include_error=True,
                            )
                            break
                        note = (
                            recorder.turn_assistant_text or "(no python cell executed)"
                        )
                        history.append_note(turn, note)
                        no_code_retries += 1
                        if no_code_retries > max_no_code_retries:
                            stop_reason = "model_output"
                            error = None
                            _save_turn(
                                turn,
                                request_text=prompt_text,
                                thread_id=outcome.thread_id,
                                turn_id=outcome.turn_id,
                                submission_attempts=gate.submission_attempts,
                                usage=recorder.turn_usage_dict,
                                stop_reason=stop_reason,
                                error=None,
                                include_error=True,
                            )
                            break
                        extra_instruction = _NO_CODE_EXTRA_INSTRUCTION
                        _save_turn(
                            turn,
                            request_text=prompt_text,
                            thread_id=outcome.thread_id,
                            turn_id=outcome.turn_id,
                            submission_attempts=gate.submission_attempts,
                            usage=recorder.turn_usage_dict,
                            stop_reason="no_code",
                        )
                else:
                    stop_reason = "tool_limit"

            if error:
                output_file.write(f"\n[{artifacts.backend}] {error}\n")
                write_jsonl(raw_file, {"type": "error", "message": error})
    except asyncio.CancelledError:
        if not setup_complete:
            raise
        process_interrupted = True
        stop_reason = "cancelled"
        error = None
        if turn > 0 and not turn_saved:
            _save_turn(
                turn,
                request_text=current_prompt_text,
                submission_attempts=gate.submission_attempts,
                usage=recorder.turn_usage_dict,
                stop_reason="cancelled",
            )
    except Exception as exc:
        if not setup_complete:
            raise
        if isinstance(exc, _CodexTurnError) and exc.cleanup_incomplete:
            cleanup_incomplete = True
        error_preceded_cancel = True
        stop_reason = "planner_error"
        error = (
            str(exc)
            if isinstance(exc, _CodexTurnError)
            else f"{type(exc).__name__}: {exc}"
        )
        if turn > 0 and not turn_saved:
            _save_turn(
                turn,
                request_text=current_prompt_text,
                submission_attempts=gate.submission_attempts,
                usage=recorder.turn_usage_dict,
                stop_reason=stop_reason,
                error=error,
                include_error=True,
            )
    finally:
        input_queue_stop.set()
        if input_queue_thread is not None:
            input_queue_thread.join(timeout=0.2)
        cancel_stack.close()
        if gate is not None:
            gate.close()
        if merged_stop_event is not None:
            merged_stop_event.set()
        try:
            if policy_tools is not None:
                policy_cancel_ok = bool(
                    await _shielded_cleanup(_cancel_policy_tools(policy_tools))
                )
                if not policy_cancel_ok:
                    cleanup_incomplete = True
                    execution_uncertain = True
        except Exception as exc:
            logger.warning("Cleanup _cancel_policy_tools failed: %s", exc)
            policy_cancel_ok = False
            cleanup_incomplete = True
            execution_uncertain = True
        finally:
            try:
                await _shielded_cleanup(_reset_runtime(fail_closed_reset=False))
            except Exception as exc:
                logger.warning("Cleanup _reset_runtime failed: %s", exc)
                cleanup_incomplete = True
            finally:
                if policy_tools is not None:
                    if getattr(policy_tools, "execution_uncertain", False) is True:
                        execution_uncertain = True
                    if cell_callback_set:
                        with contextlib.suppress(Exception):
                            policy_tools.set_cell_callback(None)
                    if cell_worker_unreaped or not policy_cancel_ok:
                        mark_unreaped = getattr(
                            policy_tools, "mark_worker_unreaped", None
                        )
                        if callable(mark_unreaped):
                            with contextlib.suppress(Exception):
                                mark_unreaped()
                    if owns_policy_tools:
                        with contextlib.suppress(Exception):
                            policy_tools.close()
                if temp_dir is not None:
                    with contextlib.suppress(Exception):
                        temp_dir.cleanup()
                if dashboard_interaction is not None:
                    if interrupt_claimed:
                        complete_interrupt = getattr(
                            dashboard_interaction, "complete_interrupt", None
                        )
                        if callable(complete_interrupt):
                            with contextlib.suppress(Exception):
                                complete_interrupt()
                    seal_interaction = getattr(
                        dashboard_interaction, "seal_interaction", None
                    )
                    if callable(seal_interaction):
                        with contextlib.suppress(Exception):
                            seal_interaction()
                try:
                    watcher_grace_s = max(_STREAM_CLEANUP_GRACE_S, 0.35)
                    for watcher in watcher_tasks:
                        with contextlib.suppress(Exception):
                            if not watcher.done():
                                try:
                                    await _shielded_cleanup(
                                        asyncio.wait_for(
                                            asyncio.shield(watcher),
                                            timeout=watcher_grace_s,
                                        )
                                    )
                                except (asyncio.TimeoutError, TimeoutError):
                                    await _shielded_cleanup(
                                        _cancel_and_reap(
                                            watcher, _STREAM_CLEANUP_GRACE_S
                                        )
                                    )
                finally:
                    if (
                        finalize_trace
                        and trace_root is not None
                        and capture_state is not None
                    ):
                        with contextlib.suppress(Exception):
                            capture_stats = finalize_codex_capture(
                                capture_state, trace_root
                            )

    last_message_path = artifacts.sidecar(".last")
    if recorder.final_response is not None:
        last_message_path.write_text(recorder.final_response, encoding="utf-8")
    transient_retries = max(
        0, retry_stats.retries_used - retry_stats.capacity_fast_retries
    )
    stats: dict[str, Any] = {
        **recorder.stats(),
        "reasoning_output_tokens": recorder.usage["total_reasoning_output_tokens"],
        "turns_used": turn,
        "cells_executed": cells_executed,
        "tool_calls": sum(len(record.calls) for record in history.records),
        "transient_retries": transient_retries,
        "capacity_fast_retries": retry_stats.capacity_fast_retries,
        "retries_used": retry_stats.retries_used,
    }
    if capture_stats is not None:
        stats["codex_trace"] = {
            "sdk_version": openai_codex.__version__,
            **capture_stats,
        }
    effective_execution_uncertain = execution_uncertain or bool(
        getattr(policy_tools, "execution_uncertain", False)
    )
    stop_info = _build_codex_stop_info(
        stop_reason=stop_reason,
        error=error,
        cleanup_complete=not cleanup_incomplete,
        category=stop_category,
        execution_certain=(
            not effective_execution_uncertain
            and stop_reason != "execution_state_unknown"
        ),
        process_interrupted=process_interrupted,
        error_preceded_cancel=error_preceded_cancel,
    )
    if stop_reason in {"cancelled", "host_error", "execution_state_unknown"}:
        effective_finish_result = None
    else:
        effective_finish_result = (
            finish_result if finish_result is not None else policy_tools.finish_result
        )
    stateless_artifacts.save_report(
        {
            "backend": artifacts.backend,
            "model": model,
            "stop_reason": stop_reason,
            "stop_info": stop_info,
            "error": error,
            "finish_result": effective_finish_result,
            "stats": stats,
            "retry_attempts": retry_stats.attempts,
            "elapsed_s": round(time.monotonic() - started_at, 3),
        }
    )
    result_error = (
        None
        if stop_reason in {"token_window_exceeded", "wall_budget_exhausted"}
        else error
    )
    result = artifacts.result(
        finish_result=effective_finish_result,
        final_response=recorder.final_response,
        stats=stats,
        stop_reason=stop_reason,
        error=result_error,
        cleanup_complete=not cleanup_incomplete,
        last_message_path=last_message_path,
    )
    result.stop_info = stop_info
    return result
