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

"""Direct streaming OpenAI Chat Completions backend without ``pydantic-ai``."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rpent.planner.backends.base import BackendResult, CaptureHook
from rpent.planner.context.adapters import request_to_openai_messages
from rpent.planner.context.types import ThinkingPart

if TYPE_CHECKING:
    from rpent.planner.context.strategy import Request

_NORMAL_FINISH_REASONS = frozenset({"stop", "tool_calls", "function_call"})


class RolloutModelError(RuntimeError):
    """A failed Chat Completions request, separate from sampled protocol retries.

    Sets ``discard_scene = False`` so transport/server outages never force a
    healthy :class:`~rpent.components.env.scene.SceneCache` to rebuild.
    """

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.discard_scene = False


@dataclass(frozen=True)
class _StreamedReply:
    content: str | None
    reasoning_content: str | None
    tool_calls: list[dict[str, Any]]
    finish_reason: str | None
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cached_input_tokens: int


def _context_overflow(body: object) -> bool:
    """Only retry a rejected context budget, never arbitrary bad requests."""
    text = str(body).lower()
    return any(
        marker in text
        for marker in (
            "context_length_exceeded",
            "minimum_output_tokens",
            "maximum context length",
        )
    )


def _rejected_response(finish_reason: str | None) -> str | None:
    """Map a truncated, filtered, or errored OpenAI finish reason to a stop reason."""
    if finish_reason == "length":
        return "response_truncated"
    if finish_reason in ("content_filter", "error"):
        return finish_reason
    return None


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _function_call(call_id: str, name: str, arguments: Any) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _parse_tool_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {"_raw": raw}
        return parsed if isinstance(parsed, dict) else {"_raw": raw}
    return {} if raw is None else {"_raw": raw}


def _normalize_tool_calls(raw: Sequence[Any], turn: int) -> list[dict[str, Any]]:
    """Preserve model call IDs and synthesize unique fallback IDs when omitted."""
    calls: list[dict[str, Any]] = []
    supplied = {
        c["id"] for c in raw if isinstance(c, dict) and isinstance(c.get("id"), str)
    }
    for index, call in enumerate(raw):
        fn = call.get("function") if isinstance(call, dict) else None
        if not isinstance(fn, dict):
            fn = {}
        cid = call.get("id") if isinstance(call, dict) else None
        if not isinstance(cid, str) or not cid:
            cid = f"call_{turn}_{index}"
            while cid in supplied:
                cid += "_"
        supplied.add(cid)
        calls.append(
            _function_call(cid, str(fn.get("name") or ""), fn.get("arguments", ""))
        )
    return calls


def _transport_error_types() -> tuple[
    type[BaseException] | None, tuple[type[BaseException], ...]
]:
    """Lazily resolve OpenAI and httpx transport error classes."""
    status_cls: type[BaseException] | None = None
    errors: list[type[BaseException]] = []
    try:
        import openai

        status_cls = openai.APIStatusError
        errors.append(openai.APIError)
    except ImportError:
        pass
    for mod_name in ("httpx2", "httpx"):
        try:
            mod = __import__(mod_name)
        except ImportError:
            continue
        for attr in ("HTTPError", "StreamError"):
            cls = getattr(mod, attr, None)
            if cls is not None:
                errors.append(cls)
    return status_cls, tuple(errors)


async def _stream_completion(
    client: Any,
    *,
    model: str,
    payload: dict[str, Any],
    max_tokens: int,
    parallel_tool_calls: bool,
    reasoning_effort: str | None,
    preserve_finish_reason: bool,
    tool_choice: str | None = None,
) -> _StreamedReply:
    """Stream one Chat Completions turn and assemble text, reasoning, and tool calls."""
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": payload["messages"],
        "tools": payload["tools"],
        "max_tokens": max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
        "parallel_tool_calls": parallel_tool_calls,
    }
    if tool_choice is not None:
        kwargs["tool_choice"] = tool_choice
    if reasoning_effort is not None:
        kwargs["reasoning_effort"] = reasoning_effort
    if preserve_finish_reason:
        kwargs["extra_body"] = {"preserve_finish_reason": True}

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls_by_index: dict[int, dict[str, str]] = {}
    finish_reason: str | None = None
    input_tokens = output_tokens = total_tokens = cached_input_tokens = 0

    async with await client.chat.completions.create(**kwargs) as stream:
        async for chunk in stream:
            if chunk.usage is not None:
                input_tokens = int(chunk.usage.prompt_tokens or 0)
                output_tokens = int(chunk.usage.completion_tokens or 0)
                total_tokens = int(chunk.usage.total_tokens or 0)
                details = chunk.usage.prompt_tokens_details
                if details is not None:
                    cached_input_tokens = int(
                        getattr(details, "cached_tokens", None) or 0
                    )
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            if choice.finish_reason is not None:
                finish_reason = choice.finish_reason
            delta = choice.delta
            if delta is None:
                continue
            if isinstance(delta.content, str) and delta.content:
                content_parts.append(delta.content)
            reasoning = getattr(delta, "reasoning_content", None)
            if isinstance(reasoning, str) and reasoning:
                reasoning_parts.append(reasoning)
            for pos, tc in enumerate(delta.tool_calls or ()):
                idx = tc.index if tc.index is not None else pos
                entry = tool_calls_by_index.setdefault(
                    idx, {"id": "", "name": "", "arguments": ""}
                )
                if tc.id:
                    entry["id"] = tc.id
                if tc.function is not None:
                    if tc.function.name:
                        entry["name"] += tc.function.name
                    if tc.function.arguments:
                        entry["arguments"] += tc.function.arguments

    tool_calls = [
        _function_call(entry["id"], entry["name"], entry["arguments"])
        for _, entry in sorted(tool_calls_by_index.items())
    ]
    return _StreamedReply(
        content="".join(content_parts) or None,
        reasoning_content="".join(reasoning_parts) or None,
        tool_calls=tool_calls,
        finish_reason=finish_reason,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cached_input_tokens=cached_input_tokens,
    )


def _require_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


class OpenAIBackend:
    """``PlannerBackend`` over a caller-owned ``AsyncOpenAI``-compatible client.

    Never closes the caller's client and never imports ``pydantic_ai``,
    ``rpent.cli``, ``rpent.dashboard``, ``rpent.session``, or ``rpent.prompt``.
    """

    transport_name: str = "openai"
    requires_auto_tool_choice: bool = False

    def __init__(
        self,
        *,
        client: Any,
        model: str,
        max_tokens: int = 8192,
        reasoning_effort: str | None = None,
        preserve_finish_reason: bool = False,
        parallel_tool_calls: bool = False,
        error_types_fn: Callable[
            [], tuple[type[BaseException] | None, tuple[type[BaseException], ...]]
        ]
        | None = None,
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string")
        self._raw_client = client
        self._client: Any | None = None
        self._model = model
        self._max_tokens = _require_positive_int("max_tokens", max_tokens)
        self._reasoning_effort = reasoning_effort
        self._preserve_finish_reason = bool(preserve_finish_reason)
        self._parallel_tool_calls = bool(parallel_tool_calls)
        self._error_types_fn = error_types_fn or _transport_error_types

    def _get_client(self) -> Any:
        if self._client is None:
            with_options = getattr(self._raw_client, "with_options", None)
            self._client = (
                with_options(max_retries=0)
                if callable(with_options)
                else self._raw_client
            )
        return self._client

    async def submit(
        self,
        request: Request,
        *,
        tools: Sequence[Any] = (),
        tool_choice: str | None = None,
        tool_gate: Any | None = None,
        capture: CaptureHook | None = None,
        **kwargs: Any,
    ) -> BackendResult:
        """Stream one Chat Completions turn and normalize into :class:`BackendResult`."""
        del tool_gate
        messages = kwargs.get("messages")
        if messages is None:
            messages = request_to_openai_messages(
                request, include_tool_name=False, prefix_tool_error=False
            )
            if not request.system:
                messages.insert(0, {"role": "system", "content": ""})
        parallel_tool_calls = bool(
            kwargs.get("parallel_tool_calls", self._parallel_tool_calls)
        )
        payload = {"messages": messages, "tools": list(tools)}
        status_err_cls, transport_errors = self._error_types_fn()
        if capture is not None:
            capture.before_request(None)
        try:
            reply = await _stream_completion(
                self._get_client(),
                model=self._model,
                payload=payload,
                max_tokens=self._max_tokens,
                parallel_tool_calls=parallel_tool_calls,
                reasoning_effort=self._reasoning_effort,
                preserve_finish_reason=self._preserve_finish_reason,
                tool_choice=tool_choice,
            )
        except Exception as exc:
            if (
                status_err_cls is not None
                and isinstance(exc, status_err_cls)
                and getattr(exc, "status_code", None) == 400
                and _context_overflow(getattr(exc, "body", None) or str(exc))
            ):
                return BackendResult(error=str(exc), is_context_overflow=True)
            if transport_errors and isinstance(exc, transport_errors):
                raise RolloutModelError(
                    str(exc), getattr(exc, "status_code", None)
                ) from exc
            raise

        reasoning = reply.reasoning_content or ""
        return BackendResult(
            text=reply.content or "",
            tool_calls=tuple(reply.tool_calls),
            finish_reason=reply.finish_reason,
            usage={
                "input_tokens": reply.input_tokens,
                "output_tokens": reply.output_tokens,
                "total_tokens": reply.total_tokens,
                "cached_input_tokens": reply.cached_input_tokens,
            },
            reasoning_text=reasoning,
            thinking_parts=(ThinkingPart(reasoning),) if reasoning else (),
        )
