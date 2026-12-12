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

import asyncio
import contextlib
from collections.abc import Mapping
from enum import Enum
from typing import Any, Literal

import openai_codex

from rpent.planner.stateless.retry import (
    _CAPACITY_ERROR_TOKENS,
    _STATUS_FIELD_KEYS,
    _TEXT_FIELD_KEYS,
)
from rpent.planner.stateless.retry import classify_error as _classify_retry_error
from rpent.planner.utils.sdk import get_field, unwrap

ErrorKind = Literal["transient", "non_retryable", "unknown"]

_CAPACITY_CODEX_CODES: frozenset[str] = frozenset(
    {
        "policycapacityunavailable",
        "serveroverloaded",
    }
)

_CODEX_NON_RETRYABLE_TOKENS: tuple[str, ...] = (
    "lacked confirmed terminal state",
    "post-accept interrupt timed out",
    "ended with unexpected status",
    "incorrect api key",
    "context_length_exceeded",
    "context length exceeded",
    "context window exceeded",
    "model not found",
    "permission denied",
    "access denied",
    "invalid_request_error",
    "billing hard limit",
)

_CODEX_EXTRA_TRANSIENT_PATTERNS: tuple[str, ...] = (
    "connection refused",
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

_STATUS_KEYS: tuple[str, ...] = _STATUS_FIELD_KEYS
_STATUS_KEYS_LOWER: frozenset[str] = frozenset(k.lower() for k in _STATUS_KEYS)
_TEXT_KEYS: tuple[str, ...] = tuple(k for k in _TEXT_FIELD_KEYS if k != "body")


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
    val: Any,
    codes: set[str],
    statuses: set[int],
    texts: list[str],
    depth: int = 0,
    seen: set[int] | None = None,
) -> None:
    if val is None or depth > 6:
        return
    if isinstance(val, Enum):
        val = val.value
    if isinstance(val, str):
        texts.append(val)
        return
    if seen is None:
        seen = set()
    obj_id = id(val)
    if obj_id in seen:
        return
    seen.add(obj_id)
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
            _walk_codex_error(cause, codes, statuses, texts, depth + 1, seen)
        if not getattr(val, "__suppress_context__", False):
            context = getattr(val, "__context__", None)
            if context is not None and context is not val and context is not cause:
                _walk_codex_error(context, codes, statuses, texts, depth + 1, seen)
        return
    if not isinstance(val, Mapping) and (unwrapped := unwrap(val)) is not val:
        _walk_codex_error(unwrapped, codes, statuses, texts, depth + 1, seen)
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
            _walk_codex_error(nested, codes, statuses, texts, depth + 1, seen)


def _classify_base_error(items: tuple[Any, ...], texts: list[str]) -> ErrorKind:
    base_kind = _classify_retry_error(*items, *texts)
    if base_kind == "non_retryable":
        return "non_retryable"
    lower_texts = [t.lower() for t in texts if t]
    for item in items:
        if isinstance(
            item,
            (
                openai_codex.TransportClosedError,
                ConnectionError,
                asyncio.TimeoutError,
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
    if base_kind == "transient":
        return "transient"
    if any(p in txt for txt in lower_texts for p in _CODEX_EXTRA_TRANSIENT_PATTERNS):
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
        or any(
            t in txt.lower()
            for txt in (*texts, *fallbacks)
            for t in _CODEX_NON_RETRYABLE_TOKENS
        )
    ):
        return "non_retryable", False
    haystack = " ".join((*texts, *fallbacks)).lower()
    capacity = bool(codes & _CAPACITY_CODEX_CODES) or any(
        p in haystack for p in _CAPACITY_ERROR_TOKENS
    )
    if (
        base_kind == "transient"
        or capacity
        or (codes & _TRANSIENT_CODEX_CODES)
        or any(s in {408, 429} or 500 <= s < 600 for s in statuses)
    ):
        return "transient", capacity
    return "unknown", capacity


def is_capacity_error(*items: Any) -> bool:
    """Return True when the error payload indicates an upstream capacity limit."""
    return classify_codex_error(*items)[1]
