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

"""Shared Codex SDK recorder, config builder, and event helpers."""

from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openai_codex

from rpent.dashboard.events import (
    DashboardEventSink,
    TranscriptEvent,
    UsageEvent,
)
from rpent.planner.base import strip_mcp_prefix
from rpent.planner.utils.agent_runtime import agent_environment, short_json
from rpent.planner.utils.sdk import (
    get_field,
    json_object,
    jsonable,
    status_field,
    unwrap,
)
from rpent.tools.base import FINISH_TOOLS, finish_payload

PROVIDER_ID = "rpent_proxy"
PROVIDER_ENV_KEY = "RPENT_CODEX_PROVIDER_KEY"

# Sandbox applied to model-generated shell commands. ``full-access`` lets the
# planner reach the same services as its tools; ``read-only`` blocks shell
# network access, so an evaluation observes only tool-driven robot actions.
_SANDBOX_MODES = {
    "read-only": openai_codex.Sandbox.read_only,
    "workspace-write": openai_codex.Sandbox.workspace_write,
    "full-access": openai_codex.Sandbox.full_access,
}


# ---------------------------------------------------------------------------
# Observation layer
# ---------------------------------------------------------------------------


@dataclass
class _Recorder:
    """Pure adapter: consume Codex SDK events, emit text + accumulate stats."""

    dashboard_events: DashboardEventSink
    turns: int = 0
    _seen_usage: set[tuple[int, ...]] = field(default_factory=set)
    tool_calls: int = 0
    usage_observed: bool = False
    usage: dict[str, int] = field(
        default_factory=lambda: {
            "total_input_tokens": 0,
            "total_cached_input_tokens": 0,
            "total_output_tokens": 0,
            "total_reasoning_output_tokens": 0,
        }
    )
    final_response: str | None = None
    finish_result: dict[str, Any] | None = None
    error: str | None = None
    interruption_diagnostics: list[str] = field(default_factory=list)

    def stats(self) -> dict[str, object]:
        """Return counters with the zeroed ``usage`` distinguishable from None.

        ``usage_observed`` tells consumers whether the SDK reported any token
        totals. Without it, the zeroed ``usage`` values mean "unknown".
        """
        stats: dict[str, object] = {
            "tool_calls": self.tool_calls,
            "usage_observed": self.usage_observed,
            **self.usage,
        }
        if self.interruption_diagnostics:
            stats["interruption_diagnostics"] = self.interruption_diagnostics
        return stats

    def observe(self, event: Any) -> str:
        method = str(get_field(event, "method", ""))
        payload = get_field(event, "payload")

        if method in {"thread/started", "turn/started"}:
            return f"[codex-system] {method}\n"
        if method == "item/completed":
            return self._render_item(get_field(payload, "item"))
        if method == "thread/tokenUsage/updated":
            if self._set_usage(get_field(payload, "token_usage")):
                return f"\n[agent] === model response {self.turns} ===\n"
            return ""
        if method == "turn/completed":
            return self._render_turn_completed(get_field(payload, "turn"))
        if "requestApproval" in method:
            return f"[codex-approval] {method}\n"
        if method in {"error", "fatal"}:
            detail = short_json(jsonable(payload), limit=500)
            retrying = bool(get_field(payload, "will_retry", False))
            if not retrying:
                self.error = detail
            label = (
                "Model connection retrying" if retrying else "Model connection failed"
            )
            self.dashboard_events.emit(
                TranscriptEvent({"type": "text", "text": f"[{label}] {detail}"})
            )
            return f"[codex-error] {detail}\n"
        return ""

    # -- per-item handlers -------------------------------------------------

    def _render_item(self, item: Any) -> str:
        item = unwrap(item)
        item_type = str(get_field(item, "type", ""))

        if item_type == "userMessage":
            text = _extract_text(get_field(item, "content"))
            return f"\n[codex][user] {text}\n" if text else ""

        if item_type in {"hookPrompt", "plan"}:
            return ""

        if item_type == "agentMessage":
            text = str(get_field(item, "text", "")).strip()
            if not text:
                return ""
            self.final_response = text
            self.dashboard_events.emit(TranscriptEvent({"type": "text", "text": text}))
            return f"\n[codex] {text}\n"

        if item_type == "reasoning":
            text = _extract_text(
                get_field(item, "summary") or get_field(item, "content")
            )
            if text:
                self.dashboard_events.emit(
                    TranscriptEvent({"type": "thinking", "text": text})
                )
            return f"[codex-reasoning] {text}\n" if text else ""

        if _is_tool_item(item):
            self.tool_calls += 1
            if item_type in {"mcpToolCall", "dynamicToolCall"}:
                name = strip_mcp_prefix(str(get_field(item, "tool", item_type)))
                self._maybe_capture_finish(name, item)
            elif item_type == "commandExecution":
                name = str(get_field(item, "command", item_type))
            else:
                name = "fileChange"
            payload = _summarise_item(item)
            data = jsonable(item)
            args = data.get("arguments", {}) if isinstance(data, dict) else {}
            self.dashboard_events.emit(
                TranscriptEvent({"type": "tool_call", "tool": name, "args": args})
            )
            self.dashboard_events.emit(
                TranscriptEvent(
                    {
                        "type": "tool_result",
                        "tool": name,
                        "result": payload,
                    }
                )
            )
            return f"[tool<-] {name}: {json.dumps(payload, ensure_ascii=False)}\n"

        return ""

    def _render_turn_completed(self, turn: Any) -> str:
        status = str(
            get_field(get_field(turn, "status"), "value", get_field(turn, "status", ""))
        )
        duration_ms = get_field(turn, "duration_ms")

        parts = ["[codex-result]", status]
        if duration_ms is not None:
            parts.append(f"duration={float(duration_ms) / 1000:.1f}s")
        usage_line = (
            f"\n[usage] in={self.usage['total_input_tokens']} "
            f"cached={self.usage['total_cached_input_tokens']} "
            f"out={self.usage['total_output_tokens']} "
            f"reasoning={self.usage['total_reasoning_output_tokens']} "
            f"tool_calls={self.tool_calls}"
        )
        return " ".join(p for p in parts if p) + usage_line + "\n"

    # -- helpers -----------------------------------------------------------

    def _set_usage(self, usage: Any) -> bool:
        """Count completed model responses, including reasoning/tool-only ones.

        The SDK updates cumulative token usage after each model response. Text
        and tool items within that response do not consume additional turns.
        Repeated notifications (including context-window-only updates) do not
        count again or overwrite newer usage totals.
        """
        key = _extract_usage_tuple(usage)
        if not any(key) or key in self._seen_usage:
            return False
        self._seen_usage.add(key)
        inp, cached, out, reasoning = key
        self.usage = {
            "total_input_tokens": inp,
            "total_cached_input_tokens": cached,
            "total_output_tokens": out,
            "total_reasoning_output_tokens": reasoning,
        }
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

    def _maybe_capture_finish(self, name: str, item: Any) -> None:
        if self.finish_result is not None:
            return
        name = name.lower()
        if name not in FINISH_TOOLS:
            return
        status = status_field(item)
        if status and status != "completed":
            return
        if get_field(item, "error") not in (None, ""):
            return
        data = jsonable(item)
        if not isinstance(data, dict):
            return
        result = data.get("result")
        if isinstance(result, dict) and ("isError" in result or "content" in result):
            if result.get("isError") is True:
                return
            content = result.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "text":
                        continue
                    payload = json_object(block.get("text"))
                    if isinstance(payload, dict) and (
                        verdict := finish_payload(name, payload)
                    ):
                        self.finish_result = verdict
                        return
            return
        payload = json_object(result)
        if isinstance(result, dict) or payload is not None:
            if payload is not None:
                self.finish_result = finish_payload(name, payload)
            return
        args = json_object(data.get("arguments"))
        if name == "finish" and isinstance(args, dict):
            self.finish_result = {"_finish": True, **args}


# ---------------------------------------------------------------------------
# Codex config overrides
# ---------------------------------------------------------------------------


def build_codex_config(
    *,
    mcp_url: str | None,
    base_url: str | None,
    api_key: str | None,
    cwd: str,
    sandbox: str = "full-access",
    trace_root: Path | None = None,
    include_disabled_skills: bool = True,
) -> Any:
    """Build the Codex child config with optional native rollout tracing.

    Args:
        mcp_url: URL of the in-process RPent MCP server, or ``None`` to attach
            no MCP server at all (used by the connectivity probe).
        base_url: Custom Responses-compatible endpoint, or ``None``.
        api_key: Key exported to the child as ``RPENT_CODEX_PROVIDER_KEY``.
        cwd: Working directory handed to the Codex child process.
        sandbox: Sandbox mode name; restricted modes need the MCP approval
            override to reach RPent tools under ``deny_all``.
        trace_root: Directory where Codex writes native rollout traces. If ``None``,
            the child inherits the parent's ``CODEX_ROLLOUT_TRACE_ROOT`` setting.
        include_disabled_skills: Whether to disable project-local ``.agents/skills``
            via ``skills.config``. Callers that build their own broader
            ``skills.config`` override may pass ``False`` to avoid redundant scans.

    Returns:
        The ``openai_codex.CodexConfig`` to open a session with.
    """
    env = agent_environment()
    if api_key:
        env[PROVIDER_ENV_KEY] = api_key
    if trace_root is not None:
        env["CODEX_ROLLOUT_TRACE_ROOT"] = str(trace_root.resolve())
    config_overrides = _codex_mcp_config_overrides(
        mcp_url=mcp_url, base_url=base_url, sandbox=sandbox
    )
    # Project development instructions and skills are excluded from planner context.
    config_overrides.append("project_doc_max_bytes=0")
    if include_disabled_skills:
        disabled_skills = [
            f"{{ path = {json.dumps(str(path.resolve()), ensure_ascii=False)}, enabled = false }}"
            for path in sorted((Path(cwd) / ".agents" / "skills").glob("*/SKILL.md"))
            if path.is_file()
        ]
        if disabled_skills:
            config_overrides.append(f"skills.config=[{', '.join(disabled_skills)}]")
    kwargs: dict[str, Any] = {
        "config_overrides": tuple(config_overrides),
        "cwd": cwd,
        "env": env,
        # use True to support (namespace tools,
        # web_search, image_generation).
        "experimental_api": True,
    }
    if codex_bin := os.environ.get("CODEX_BIN"):
        kwargs["codex_bin"] = codex_bin
    return openai_codex.CodexConfig(**kwargs)


def _codex_mcp_config_overrides(
    *,
    mcp_url: str | None,
    base_url: str | None,
    sandbox: str = "full-access",
) -> list[str]:
    config: list[tuple[str, Any]] = []
    if mcp_url:
        config.append(("mcp_servers.rpent.url", mcp_url))
        # A restricted sandbox asks for approval before every MCP call, and
        # RPent's policy denies all prompts. The server is the planner's own
        # tool boundary, so approve its tools explicitly. This does not grant
        # shell permissions.
        if sandbox != "full-access":
            config.append(("mcp_servers.rpent.default_tools_approval_mode", "approve"))
    if base_url:
        normalized = base_url.rstrip("/")
        if not normalized.endswith("/v1"):
            normalized = normalized + "/v1"
        config.extend(
            [
                ("model_provider", PROVIDER_ID),
                (f"model_providers.{PROVIDER_ID}.name", PROVIDER_ID),
                (f"model_providers.{PROVIDER_ID}.base_url", normalized),
                (f"model_providers.{PROVIDER_ID}.wire_api", "responses"),
                (f"model_providers.{PROVIDER_ID}.env_key", PROVIDER_ENV_KEY),
            ]
        )
    model_context_window = os.environ.get("CODEX_MODEL_CONTEXT_WINDOW", None)
    if model_context_window is not None:
        config.append(("model_context_window", int(model_context_window)))
    auto_compact_token_limit = os.environ.get("CODEX_AUTO_COMPACT_TOKEN_LIMIT", None)
    if auto_compact_token_limit is not None:
        config.append(("model_auto_compact_token_limit", int(auto_compact_token_limit)))
    return [f"{key}={json.dumps(value)}" for key, value in config]


# ---------------------------------------------------------------------------
# SDK utilities
# ---------------------------------------------------------------------------


def _is_tool_item(item: Any) -> bool:
    return str(get_field(unwrap(item), "type", "")) in {
        "mcpToolCall",
        "dynamicToolCall",
        "commandExecution",
        "fileChange",
    }


def _summarise_item(item: Any) -> dict[str, Any]:
    data = jsonable(item)
    if not isinstance(data, dict):
        return {"size": _payload_size(data)}

    summary: dict[str, Any] = {}
    for key in ("path", "file_path", "filename", "status", "state", "exit_code"):
        value = data.get(key)
        if value not in (None, ""):
            summary[key] = value
    if command := (data.get("command") or data.get("cmd")):
        command_text = str(command)
        if len(command_text) > 200:
            command_text = command_text[:200] + f"...(+{len(command_text) - 200})"
        summary["command"] = command_text
    for key in ("content", "text", "output", "stdout", "stderr", "result"):
        if key in data and data[key] not in (None, ""):
            summary[f"{key}_size"] = _payload_size(data[key])

    if not summary:
        summary["keys"] = sorted(
            key for key in data if key not in {"content", "text", "output"}
        )
    return summary


def _extract_text(value: Any) -> str:
    value = unwrap(value)
    if hasattr(value, "model_dump"):
        value = jsonable(value)
    if isinstance(value, str):
        text = value.strip()
        if "data:image" in text or (
            "base64" in text and ("image" in text or "iVBOR" in text)
        ):
            return "<image omitted>"
        return text
    if isinstance(value, (list, tuple)):
        parts = [_extract_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            text = _extract_text(value["text"])
            if text:
                return text
        for key in ("summary", "content"):
            nested = _extract_text(value.get(key))
            if nested:
                return nested
    return ""


_USAGE_KEYS = (
    ("input_tokens", "inputTokens"),
    ("cached_input_tokens", "cachedInputTokens"),
    ("output_tokens", "outputTokens"),
    ("reasoning_output_tokens", "reasoningOutputTokens"),
)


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
        b
        for keys in (
            ("total", "total_token_usage", "totalTokenUsage"),
            ("last", "last_token_usage", "lastTokenUsage"),
        )
        if (b := next((v for k in keys if (v := get_field(usage, k))), None))
        is not None
    ] or [usage]
    for bucket in buckets:
        vals = tuple(_int_any(bucket, *pair) for pair in _USAGE_KEYS)
        if any(vals):
            return vals  # type: ignore[return-value]
    return (0, 0, 0, 0)


def _payload_size(value: Any) -> int:
    return len(str(value or ""))
