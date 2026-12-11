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

"""Structured runtime error classification for stateless Codex turns."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

import openai_codex

from rpent.planner.utils.sdk import get_field, unwrap

ErrorKind = Literal["transient", "non_retryable", "unknown"]

_CAPACITY_PATTERNS: tuple[str, ...] = ("at capacity",)

_CODEX_NON_RETRYABLE_TOKENS: tuple[str, ...] = (
    "lacked confirmed terminal state",
    "post-accept interrupt timed out",
    "ended with unexpected status",
)

_BASE_NON_RETRYABLE_PATTERNS: tuple[str, ...] = (
    "invalid api key",
    "incorrect api key",
    "invalid_api_key",
    "authentication failed",
    "authentication_failed",
    "insufficient_quota",
    "context_length_exceeded",
    "context length exceeded",
    "context window exceeded",
    "model_not_found",
    "model not found",
    "permission denied",
    "access denied",
    "invalid_request_error",
    "billing hard limit",
    "unauthorized",
    "forbidden",
    "quota exceeded",
    "usage limit exceeded",
    "usage_limit_exceeded",
    "hit your usage limit",
    "spend limit exceeded",
    "api_key_spend_limit_exceeded",
    "session_budget_exceeded",
)

_NON_RETRYABLE_HTTP_RE = re.compile(
    r"(?:^\s*(401|403)\s*$"
    r"|(?:http(?:\s+status)?|status(?:\s+code)?|unexpected\s+status"
    r"|http_status_code|httpstatuscode|error\s+code|code)\s*[:=]?\s*(401|403)\b"
    r"|\b(401|403)\s+(?:unauthorized|forbidden)\b)",
    re.IGNORECASE,
)

_TRANSIENT_HTTP_RE = re.compile(
    r"(?:^\s*(408|429|500|502|503|504)\s*$"
    r"|(?:http(?:\s+status)?|status(?:\s+code)?|unexpected\s+status"
    r"|http_status_code|httpstatuscode|error\s+code|code)\s*[:=]?\s*"
    r"(408|429|500|502|503|504)\b"
    r"|\b(408|429|500|502|503|504)\s+(?:request\s+timeout|too\s+many\s+requests"
    r"|internal\s+server\s+error|bad\s+gateway|service\s+unavailable"
    r"|gateway\s+timeout)\b)",
    re.IGNORECASE,
)

_BASE_TRANSIENT_PATTERNS: tuple[str, ...] = (
    "at capacity",
    "rate limit",
    "rate_limit",
    "too many requests",
    "server overloaded",
    "overloaded",
    "service unavailable",
    "temporarily unavailable",
    "bad gateway",
    "gateway timeout",
    "connection reset",
    "connection refused",
    "connection aborted",
    "broken pipe",
    "stream disconnected",
    "timed out",
    "timeout",
    "internal server error",
    "eof occurred",
    "try again",
)

_NON_RETRYABLE_CODEX_CODES: frozenset[str] = frozenset(
    {
        "contextwindowexceeded",
        "sessionbudgetexceeded",
        "usagelimitexceeded",
        "apikeyspendlimitexceeded",
        "projectspendlimitexceeded",
        "organizationspendlimitexceeded",
        "modelnotfound",
        "cyberpolicy",
        "biopolicy",
        "misalignmentpolicyviolation",
        "toomanydenials",
        "unauthorized",
        "badrequest",
        "sandboxerror",
        "inferencehookdenied",
    }
)

_TRANSIENT_CODEX_CODES: frozenset[str] = frozenset(
    {
        "ratelimitexceeded",
        "flexunavailable",
        "serveroverloaded",
        "policycapacityunavailable",
        "internalservererror",
        "responsestreamdisconnected",
        "responsetoomanyfailedattempts",
        "httpconnectionfailed",
        "responsestreamconnectionfailed",
    }
)

_STATUS_KEYS: tuple[str, ...] = (
    "http_status_code",
    "httpStatusCode",
    "status_code",
    "statusCode",
)
_STATUS_KEYS_LOWER: frozenset[str] = frozenset(k.lower() for k in _STATUS_KEYS)
_TEXT_KEYS: tuple[str, ...] = (
    "additional_details",
    "additionalDetails",
    "message",
    "error",
    "detail",
    "details",
)


@dataclass(frozen=True)
class CodexErrorClassification:
    """Structured classification outcome for a Codex turn/stream failure."""

    kind: ErrorKind
    is_capacity: bool
    retryable: bool
    retry_kind: str | None = None


def _norm_code(value: str) -> str:
    return value.strip().lower().replace("_", "")


def _collect_codex_info(
    info: Any, codes: set[str], statuses: set[int], depth: int = 0
) -> None:
    if info is None or depth > 6:
        return
    if isinstance(info, Enum):
        info = info.value
    if isinstance(info, str):
        codes.add(_norm_code(info))
        return
    if not isinstance(info, Mapping):
        if (unwrapped := unwrap(info)) is not info:
            _collect_codex_info(unwrapped, codes, statuses, depth + 1)
            return
        fields = getattr(type(info), "model_fields", None)
        if not isinstance(fields, Mapping):
            for key in _STATUS_KEYS:
                if type(raw := get_field(info, key)) is int:
                    statuses.add(raw)
            return
        items = [(n, v) for n in fields if (v := get_field(info, n)) is not None]
    else:
        items = list(info.items())
    for key, val in items:
        low = str(key).strip().lower()
        if low in _STATUS_KEYS_LOWER:
            if type(val) is int:
                statuses.add(val)
        else:
            codes.add(_norm_code(low))
            _collect_codex_info(val, codes, statuses, depth + 1)


def _walk_codex_error(
    val: Any, codes: set[str], statuses: set[int], texts: list[str], depth: int = 0
) -> None:
    if val is None or depth > 6:
        return
    if isinstance(val, Enum):
        val = val.value
    if isinstance(val, str):
        texts.append(val)
        return
    if isinstance(val, BaseException):
        texts.append(str(val))
        for key in ("codex_error_info", "codexErrorInfo"):
            if (info := get_field(val, key)) is not None:
                _collect_codex_info(info, codes, statuses, depth + 1)
        for key in _STATUS_KEYS:
            if type(raw := get_field(val, key)) is int:
                statuses.add(raw)
        resp = getattr(val, "response", None)
        if resp is not None:
            for key in _STATUS_KEYS:
                if type(raw := get_field(resp, key)) is int:
                    statuses.add(raw)
        cause = getattr(val, "__cause__", None)
        if cause is not None and cause is not val:
            _walk_codex_error(cause, codes, statuses, texts, depth + 1)
        return
    if not isinstance(val, Mapping) and (unwrapped := unwrap(val)) is not val:
        _walk_codex_error(unwrapped, codes, statuses, texts, depth + 1)
        return
    read = val.get if isinstance(val, Mapping) else lambda k: get_field(val, k)
    for key in ("codex_error_info", "codexErrorInfo"):
        if (info := read(key)) is not None:
            _collect_codex_info(info, codes, statuses, depth + 1)
    for key in _STATUS_KEYS:
        if type(raw := read(key)) is int:
            statuses.add(raw)
    for key in _TEXT_KEYS:
        if (nested := read(key)) is not None:
            _walk_codex_error(nested, codes, statuses, texts, depth + 1)


def _classify_base_error(items: tuple[Any, ...], texts: list[str]) -> ErrorKind:
    lower_texts = [t.lower() for t in texts if t]
    if any(
        p in txt for txt in lower_texts for p in _BASE_NON_RETRYABLE_PATTERNS
    ) or any(_NON_RETRYABLE_HTTP_RE.search(txt) for txt in texts if txt):
        return "non_retryable"
    for item in items:
        if isinstance(
            item,
            (
                openai_codex.TransportClosedError,
                ConnectionError,
                TimeoutError,
                BrokenPipeError,
                EOFError,
            ),
        ):
            return "transient"
        if isinstance(item, BaseException):
            with contextlib.suppress(Exception):
                if openai_codex.is_retryable_error(item):
                    return "transient"
    if any(p in txt for txt in lower_texts for p in _BASE_TRANSIENT_PATTERNS) or any(
        _TRANSIENT_HTTP_RE.search(txt) for txt in texts if txt
    ):
        return "transient"
    return "unknown"


def classify_codex_error(*items: Any) -> tuple[ErrorKind, bool]:
    """Classify Codex error payloads, exceptions, or texts into ``(kind, is_capacity)``."""
    codes: set[str] = set()
    statuses: set[int] = set()
    texts: list[str] = []
    fallbacks: list[str] = []
    for item in items:
        before = len(texts)
        _walk_codex_error(item, codes, statuses, texts)
        if len(texts) == before and item is not None:
            fallbacks.append(str(item))
    base_kind = _classify_base_error(items, texts)
    if (
        base_kind == "non_retryable"
        or (codes & _NON_RETRYABLE_CODEX_CODES)
        or any(400 <= s < 500 and s not in {408, 429} for s in statuses)
        or any(t in txt.lower() for txt in texts for t in _CODEX_NON_RETRYABLE_TOKENS)
    ):
        return "non_retryable", False
    haystack = " ".join((*texts, *fallbacks)).lower()
    capacity = any(p in haystack for p in _CAPACITY_PATTERNS)
    if (
        base_kind == "transient"
        or (codes & _TRANSIENT_CODEX_CODES)
        or any(s in {408, 429} or 500 <= s < 600 for s in statuses)
    ):
        return "transient", capacity
    return "unknown", capacity


def classify_codex_failure(
    *items: Any, retry_count: int = 0
) -> CodexErrorClassification:
    """Classify a Codex turn/stream failure into retryable decision and retry kind."""
    kind, is_capacity = classify_codex_error(*items)
    if kind == "non_retryable":
        return CodexErrorClassification(
            kind="non_retryable",
            is_capacity=False,
            retryable=False,
            retry_kind=None,
        )
    retryable = is_capacity or kind == "transient" or retry_count > 0
    if is_capacity:
        retry_kind: str | None = "capacity_fast_retry"
    elif retryable:
        retry_kind = "timeout_or_other"
    else:
        retry_kind = None
    return CodexErrorClassification(
        kind=kind,
        is_capacity=is_capacity,
        retryable=retryable,
        retry_kind=retry_kind,
    )


def is_capacity_error(*items: Any) -> bool:
    """Return True when the error payload indicates an upstream capacity limit."""
    return classify_codex_error(*items)[1]
