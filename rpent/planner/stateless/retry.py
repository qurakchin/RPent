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

"""Error classification, backoff, wall-budget gating, and async retry loop for stateless API turns."""

from __future__ import annotations

import asyncio
import math
import random
import re
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, TypeVar

from rpent.planner.utils.sdk import get_field, unwrap
from rpent.utils.logging import get_logger

logger = get_logger("stateless")

DEFAULT_TURN_TIMEOUT_S = 600.0
DEFAULT_TURN_RETRIES = 3
DEFAULT_UNBOUNDED_CAPACITY_RETRIES = 6
DEFAULT_RETRY_BACKOFFS_S: tuple[float, ...] = (30.0, 60.0, 120.0, 240.0)
DEFAULT_TURN_RETRY_BACKOFF_S = 30.0
DEFAULT_TURN_RETRY_MAX_BACKOFF_S = 240.0
DEFAULT_MIN_ATTEMPT_BUDGET_S = 30.0

_STATUS_FIELD_KEYS = ("http_status_code", "httpStatusCode", "status_code", "statusCode")
_STATUS_KEYS_LOWER: frozenset[str] = frozenset(k.lower() for k in _STATUS_FIELD_KEYS)
_TEXT_FIELD_KEYS = (
    "additional_details",
    "additionalDetails",
    "message",
    "error",
    "detail",
    "details",
    "body",
)
_CAPACITY_ERROR_TOKENS: tuple[str, ...] = (
    "at capacity",
    "capacity exceeded",
    "over capacity",
    "server is overloaded",
)
_CAPACITY_CODEX_CODES: frozenset[str] = frozenset(
    {"policycapacityunavailable", "serveroverloaded"}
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
_TRANSIENT_ERROR_TOKENS = (
    "at capacity",
    "stream disconnected",
    "response_stream_disconnected",
    "stream closed before",
    "reconnecting",
    "rate limit",
    "rate_limit",
    "too many requests",
    "temporarily unavailable",
    "service unavailable",
    "overloaded",
    "bad gateway",
    "gateway timeout",
    "internal server error",
    "serveroverloaded",
    "server_overloaded",
    "http_connection_failed",
    "workspace routing",
    "connection reset",
    "connection closed",
    "connection aborted",
    "broken pipe",
    "timed out",
    "timeout",
)
_NON_RETRYABLE_ERROR_TOKENS = (
    "usagelimitexceeded",
    "usage_limit_exceeded",
    "usage limit exceeded",
    "hit your usage limit",
    "apikeyspendlimitexceeded",
    "api_key_spend_limit_exceeded",
    "projectspendlimitexceeded",
    "project_spend_limit_exceeded",
    "organizationspendlimitexceeded",
    "organization_spend_limit_exceeded",
    "sessionbudgetexceeded",
    "session_budget_exceeded",
    "spend limit exceeded",
    "insufficient_quota",
    "quota exceeded",
    "unauthorized",
    "forbidden",
    "invalid_api_key",
    "invalid api key",
    "authentication failed",
    "authentication_failed",
    "modelnotfound",
    "model_not_found",
)
_NON_RETRYABLE_HTTP_RE = re.compile(
    r"(?:^\s*(400|401|403|404|405|422)\s*$"
    r"|(?:http(?:\s+status)?|status(?:\s+code)?|unexpected\s+status"
    r"|http_status_code|httpstatuscode|error\s+code|code)\s*[:=]?\s*"
    r"(400|401|403|404|405|422)\b"
    r"|\b(400|401|403|404|405|422)\s+(?:bad\s+request|unauthorized|forbidden"
    r"|not\s+found|method\s+not\s+allowed|unprocessable\s+entity)\b)",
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

ErrorKind = Literal["non_retryable", "transient", "unknown"]
T = TypeVar("T")


@dataclass
class _ErrorSignals:
    codes: set[str] = field(default_factory=set)
    statuses: set[int] = field(default_factory=set)
    texts: list[str] = field(default_factory=list)
    fallbacks: list[str] = field(default_factory=list)


def _norm_codex_code(value: str) -> str:
    return value.strip().lower().replace("_", "")


def _collect_codex_info(
    info: Any, codes: set[str], statuses: set[int], depth: int = 0
) -> None:
    if info is None or depth > 6:
        return
    if isinstance(info, Enum):
        info = info.value
    if isinstance(info, str):
        codes.add(_norm_codex_code(info))
        return
    if not isinstance(info, Mapping):
        if (unwrapped := unwrap(info)) is not info:
            _collect_codex_info(unwrapped, codes, statuses, depth + 1)
            return
        fields = getattr(type(info), "model_fields", None)
        if not isinstance(fields, Mapping):
            for key in _STATUS_FIELD_KEYS:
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
            codes.add(_norm_codex_code(low))
            _collect_codex_info(val, codes, statuses, depth + 1)


def _extract_error_signals(
    value: Any,
    signals: _ErrorSignals,
    *,
    depth: int = 0,
    seen: set[int] | None = None,
) -> None:
    if value is None or depth > 6:
        return
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, str):
        signals.texts.append(value)
        return
    if seen is None:
        seen = set()
    obj_id = id(value)
    if obj_id in seen:
        return
    seen.add(obj_id)
    if isinstance(value, BaseException):
        signals.texts.append(str(value))
        for key in ("codex_error_info", "codexErrorInfo"):
            if (info := get_field(value, key)) is not None:
                _collect_codex_info(info, signals.codes, signals.statuses, depth + 1)
        for key in _STATUS_FIELD_KEYS:
            if type(raw := get_field(value, key)) is int:
                signals.statuses.add(raw)
        resp = getattr(value, "response", None)
        if resp is not None:
            for key in _STATUS_FIELD_KEYS:
                if type(raw := get_field(resp, key)) is int:
                    signals.statuses.add(raw)
        body = getattr(value, "body", None)
        if body is not None:
            _extract_error_signals(body, signals, depth=depth + 1, seen=seen)
        cause = getattr(value, "__cause__", None)
        if cause is not None and cause is not value:
            _extract_error_signals(cause, signals, depth=depth + 1, seen=seen)
        if not getattr(value, "__suppress_context__", False):
            context = getattr(value, "__context__", None)
            if context is not None and context is not value and context is not cause:
                _extract_error_signals(context, signals, depth=depth + 1, seen=seen)
        return
    if not isinstance(value, Mapping) and (unwrapped := unwrap(value)) is not value:
        _extract_error_signals(unwrapped, signals, depth=depth + 1, seen=seen)
        return
    read = value.get if isinstance(value, Mapping) else lambda k: get_field(value, k)
    for key in ("codex_error_info", "codexErrorInfo"):
        if (info := read(key)) is not None:
            _collect_codex_info(info, signals.codes, signals.statuses, depth + 1)
    for key in _STATUS_FIELD_KEYS:
        if type(raw := read(key)) is int:
            signals.statuses.add(raw)
    for key in _TEXT_FIELD_KEYS:
        if (nested := read(key)) is not None:
            _extract_error_signals(nested, signals, depth=depth + 1, seen=seen)


def _collect_signals(*items: Any) -> _ErrorSignals:
    signals = _ErrorSignals()
    for item in items:
        before = len(signals.texts)
        _extract_error_signals(item, signals)
        if len(signals.texts) == before and item is not None:
            signals.fallbacks.append(str(item))
    return signals


def _classify_base_signals(signals: _ErrorSignals) -> ErrorKind:
    if any(400 <= s < 500 and s not in {408, 429} for s in signals.statuses):
        return "non_retryable"
    for text in signals.texts:
        lower = text.lower()
        if any(
            t in lower for t in _NON_RETRYABLE_ERROR_TOKENS
        ) or _NON_RETRYABLE_HTTP_RE.search(text):
            return "non_retryable"
    if any(s in {408, 429} or 500 <= s < 600 for s in signals.statuses):
        return "transient"
    for text in signals.texts:
        lower = text.lower()
        if any(
            t in lower for t in _TRANSIENT_ERROR_TOKENS
        ) or _TRANSIENT_HTTP_RE.search(text):
            return "transient"
    return "unknown"


def classify_error(*payloads_or_texts: Any) -> ErrorKind:
    """Classify an API error as ``non_retryable``, ``transient``, or ``unknown``.

    Non-retryable 4xx HTTP statuses and permanent error tokens always take
    precedence over transient hints.
    """
    return _classify_base_signals(_collect_signals(*payloads_or_texts))


def classify_codex_error(*items: Any) -> tuple[ErrorKind, bool]:
    """Classify Codex error payloads, exceptions, or texts into ``(kind, is_capacity)``."""
    signals = _collect_signals(*items)
    base_kind = _classify_base_signals(signals)
    if (
        base_kind == "non_retryable"
        or (signals.codes & _NON_RETRYABLE_CODEX_CODES)
        or any(
            t in txt.lower()
            for txt in (*signals.texts, *signals.fallbacks)
            for t in _CODEX_NON_RETRYABLE_TOKENS
        )
    ):
        return "non_retryable", False

    haystack = " ".join((*signals.texts, *signals.fallbacks)).lower()
    capacity = bool(signals.codes & _CAPACITY_CODEX_CODES) or any(
        p in haystack for p in _CAPACITY_ERROR_TOKENS
    )

    if base_kind != "transient":
        for item in items:
            if isinstance(
                item,
                (
                    ConnectionError,
                    asyncio.TimeoutError,
                    TimeoutError,
                    BrokenPipeError,
                    EOFError,
                ),
            ) or (
                isinstance(item, BaseException)
                and any(
                    cls.__name__ == "TransportClosedError"
                    for cls in type(item).__mro__
                )
            ):
                base_kind = "transient"
                break
            if isinstance(item, BaseException) and (
                getattr(item, "retryable", None) is True
                or getattr(item, "will_retry", None) is True
            ):
                base_kind = "transient"
                break
        if base_kind == "unknown" and any(
            p in txt.lower()
            for txt in signals.texts
            if txt
            for p in _CODEX_EXTRA_TRANSIENT_PATTERNS
        ):
            base_kind = "transient"

    if (
        base_kind == "transient"
        or capacity
        or (signals.codes & _TRANSIENT_CODEX_CODES)
    ):
        return "transient", capacity
    return "unknown", capacity


def is_capacity_error(*payloads_or_texts: Any) -> bool:
    """Return True when a retryable error payload indicates upstream capacity exhaustion."""
    return classify_codex_error(*payloads_or_texts)[1]


def _is_timeout_error(exc: BaseException) -> bool:
    """Return True if ``exc`` or its cause/context chain represents a timeout."""
    seen: set[int] = set()
    stack: list[BaseException | None] = [exc]
    while stack:
        cur = stack.pop()
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, (TimeoutError, asyncio.TimeoutError)):
            return True
        if "timeout" in type(cur).__name__.lower():
            return True
        msg = str(cur).lower()
        if "timed out" in msg or "timeout" in msg:
            return True
        stack.append(getattr(cur, "__cause__", None))
        stack.append(getattr(cur, "__context__", None))
    return False


def is_transient_exception(exc: BaseException) -> bool:
    """Return True when ``exc`` is a transient error safe to retry."""
    if isinstance(
        exc,
        (
            asyncio.CancelledError,
            KeyboardInterrupt,
            SystemExit,
            WallBudgetExhaustedError,
        ),
    ):
        return False
    kind = classify_error(exc, f"{type(exc).__name__}: {exc}")
    if kind == "non_retryable":
        return False
    if kind == "transient":
        return True
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError))


def retry_backoff_seconds(
    retry_index: int = 0,
    *,
    backoffs_s: Sequence[float] = DEFAULT_RETRY_BACKOFFS_S,
    jitter: bool = True,
) -> float:
    """Compute bounded exponential retry delay with optional jitter (up to 5 s)."""
    idx = max(0, retry_index)
    if backoffs_s:
        base_delay = float(backoffs_s[min(idx, len(backoffs_s) - 1)])
    else:
        exponent = min(idx, 4)
        base_delay = min(
            DEFAULT_TURN_RETRY_BACKOFF_S * (2**exponent),
            DEFAULT_TURN_RETRY_MAX_BACKOFF_S,
        )
    if base_delay <= 0.0:
        return 0.0
    if not jitter:
        return base_delay
    return base_delay + random.uniform(0.0, min(5.0, base_delay * 0.25))


class WallBudgetExhaustedError(TimeoutError):
    """Raised when remaining wall budget cannot cover another attempt or retry."""

    def __init__(self, detail: str, *, retry_blocked: bool = False) -> None:
        super().__init__(detail)
        self.detail = detail
        self.retry_blocked = retry_blocked

    @property
    def stop_reason(self) -> str:
        return (
            "retry_wall_budget_exhausted"
            if self.retry_blocked
            else "wall_budget_exhausted"
        )


def _validate_backoff_value(value: Any, name: str) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{name} values must be finite and non-negative")


@dataclass(frozen=True)
class RetryBudget:
    """Run-level wall/turn timeout, backoff, and cancellation inputs."""

    turn_timeout_s: float | None = DEFAULT_TURN_TIMEOUT_S
    wall_timeout_s: float | None = None
    started: float = field(default_factory=time.monotonic)
    max_retries: int = DEFAULT_TURN_RETRIES
    max_capacity_retries: int | None = None
    capacity_backoff_s: float | None = None
    capacity_backoffs_s: tuple[float, ...] = DEFAULT_RETRY_BACKOFFS_S
    backoffs_s: tuple[float, ...] = DEFAULT_RETRY_BACKOFFS_S
    jitter: bool = True
    stop_event: asyncio.Event | threading.Event | None = None

    def __post_init__(self) -> None:
        for val in self.backoffs_s:
            _validate_backoff_value(val, "backoffs_s")
        for val in self.capacity_backoffs_s:
            _validate_backoff_value(val, "capacity_backoffs_s")
        if self.capacity_backoff_s is not None:
            _validate_backoff_value(self.capacity_backoff_s, "capacity_backoff_s")

    @property
    def min_attempt_budget_s(self) -> float:
        if self.wall_timeout_s is None:
            return 0.0
        return min(DEFAULT_MIN_ATTEMPT_BUDGET_S, self.wall_timeout_s * 0.1)

    def remaining_wall_s(self) -> float | None:
        if self.wall_timeout_s is None:
            return None
        return self.wall_timeout_s - (time.monotonic() - self.started)

    def is_stopped(self) -> bool:
        return self.stop_event is not None and self.stop_event.is_set()

    def effective_max_capacity_retries(self) -> int | None:
        """Return the effective capacity retry cap, preventing unbounded loops."""
        if self.max_capacity_retries is not None:
            return self.max_capacity_retries
        if self.wall_timeout_s is not None:
            return None
        return DEFAULT_UNBOUNDED_CAPACITY_RETRIES

    def compute_backoff_s(self, retry_index: int) -> float:
        return retry_backoff_seconds(
            retry_index,
            backoffs_s=self.backoffs_s,
            jitter=self.jitter,
        )

    def compute_capacity_backoff_s(self, retry_index: int) -> float:
        if self.capacity_backoff_s is not None:
            return max(0.0, float(self.capacity_backoff_s))
        return retry_backoff_seconds(
            retry_index,
            backoffs_s=self.capacity_backoffs_s,
            jitter=self.jitter,
        )

    def compute_attempt_timeout_s(
        self, *, turn: int | None = None, attempt_index: int = 1
    ) -> tuple[float | None, str | None]:
        """Clamp per-turn timeout against remaining wall budget.

        Returns ``(attempt_timeout_s, None)`` when another attempt is allowed,
        or ``(None, wall_exhausted_detail)`` when the remaining wall budget is
        at or below ``min_attempt_budget_s``.
        """
        remaining_wall = self.remaining_wall_s()
        if remaining_wall is None:
            return self.turn_timeout_s, None
        if remaining_wall <= self.min_attempt_budget_s:
            assert self.wall_timeout_s is not None
            turn_label = f"turn {turn} " if turn is not None else ""
            detail = (
                f"episode wall budget {self.wall_timeout_s:g}s exhausted "
                f"before {turn_label}attempt {attempt_index} "
                f"(remaining={max(0.0, remaining_wall):.1f}s)"
            )
            return None, detail
        if self.turn_timeout_s is None:
            return remaining_wall, None
        return min(self.turn_timeout_s, remaining_wall), None

    def check_retry_wall_budget(
        self, backoff_s: float, *, turn: int | None = None
    ) -> str | None:
        """Return a detail string if waiting ``backoff_s`` would exhaust wall budget."""
        remaining = self.remaining_wall_s()
        if remaining is None:
            return None
        min_budget = self.min_attempt_budget_s
        if (remaining - backoff_s) <= min_budget:
            turn_label = f" on turn {turn}" if turn is not None else ""
            return (
                f"insufficient episode wall budget for retry{turn_label} "
                f"(remaining={max(0.0, remaining):.1f}s, backoff={backoff_s:.1f}s, "
                f"min_attempt={min_budget:.1f}s)"
            )
        return None


@dataclass
class RetryStats:
    """Retry and attempt counters accumulated across a turn or run."""

    retries_used: int = 0
    capacity_fast_retries: int = 0
    attempts: list[dict[str, Any]] = field(default_factory=list)


async def wait_with_stop(
    delay_s: float,
    stop_event: asyncio.Event | threading.Event | None = None,
) -> bool:
    """Sleep up to ``delay_s`` seconds, waking early if ``stop_event`` is set.

    Returns ``True`` if interrupted by ``stop_event``, ``False`` if the delay
    elapsed normally. Propagates ``asyncio.CancelledError`` immediately.
    """
    if stop_event is not None and stop_event.is_set():
        return True
    if delay_s <= 0.0:
        return False
    if stop_event is None:
        await asyncio.sleep(delay_s)
        return False
    if isinstance(stop_event, asyncio.Event):
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay_s)
            return True
        except asyncio.TimeoutError:
            return False
    deadline = time.monotonic() + delay_s
    while True:
        if stop_event.is_set():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return False
        await asyncio.sleep(min(remaining, 0.05))


async def run_with_transient_retries(
    operation: Callable[[float | None], Awaitable[T]],
    *,
    budget: RetryBudget,
    stats: RetryStats | None = None,
    turn: int | None = None,
    is_retryable: Callable[[Exception], bool] | None = None,
    is_capacity_error: Callable[[Exception], bool] | None = None,
    enforce_outer_timeout: bool = True,
    has_executed_cells: Callable[[], bool] | None = None,
) -> T:
    """Run ``operation(attempt_timeout_s)`` with bounded transient-error retries."""
    turn_retries = 0
    capacity_retries = 0
    attempt = 0
    while True:
        if budget.is_stopped():
            raise asyncio.CancelledError
        attempt += 1
        attempt_timeout_s, wall_detail = budget.compute_attempt_timeout_s(
            turn=turn, attempt_index=attempt
        )
        if wall_detail is not None:
            logger.warning("Stateless turn stopping cleanly: %s", wall_detail)
            raise WallBudgetExhaustedError(wall_detail, retry_blocked=(attempt > 1))

        remaining_before = budget.remaining_wall_s()
        clamped_wall = (
            attempt_timeout_s is not None
            and remaining_before is not None
            and (
                budget.turn_timeout_s is None
                or remaining_before <= budget.turn_timeout_s
            )
        )

        started = time.monotonic()
        try:
            if attempt_timeout_s is not None and enforce_outer_timeout:
                result = await asyncio.wait_for(
                    operation(attempt_timeout_s), timeout=attempt_timeout_s
                )
            else:
                result = await operation(attempt_timeout_s)
        except asyncio.CancelledError:
            if stats is not None:
                stats.attempts.append(
                    {
                        "turn": turn,
                        "attempt": attempt,
                        "status": "cancelled",
                        "retryable": False,
                        "error": "cancelled",
                        "elapsed_s": round(time.monotonic() - started, 4),
                    }
                )
            raise
        except Exception as exc:
            elapsed_s = round(time.monotonic() - started, 4)
            stopped = budget.is_stopped()
            if stopped and isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
                if stats is not None:
                    stats.attempts.append(
                        {
                            "turn": turn,
                            "attempt": attempt,
                            "status": "cancelled",
                            "retryable": False,
                            "error": "cancelled",
                            "elapsed_s": elapsed_s,
                        }
                    )
                raise asyncio.CancelledError from None
            capacity_err = (
                is_capacity_error(exc) if is_capacity_error is not None else False
            )
            classifier = (
                is_retryable if is_retryable is not None else is_transient_exception
            )
            retryable = capacity_err or classifier(exc)
            if stopped and (retryable or _is_timeout_error(exc)):
                if stats is not None:
                    stats.attempts.append(
                        {
                            "turn": turn,
                            "attempt": attempt,
                            "status": "cancelled",
                            "retryable": False,
                            "error": "cancelled",
                            "elapsed_s": elapsed_s,
                        }
                    )
                raise asyncio.CancelledError from None
            record: dict[str, Any] = {
                "turn": turn,
                "attempt": attempt,
                "status": "error",
                "retryable": retryable,
                "capacity": capacity_err,
                "error": f"{type(exc).__name__}: {exc}",
                "elapsed_s": elapsed_s,
            }
            if stats is not None:
                stats.attempts.append(record)
            if not retryable:
                raise
            if clamped_wall and _is_timeout_error(exc):
                remaining_after = budget.remaining_wall_s()
                if (
                    remaining_after is not None
                    and remaining_after <= budget.min_attempt_budget_s
                ):
                    record["clamped_wall"] = True
                    assert budget.wall_timeout_s is not None
                    turn_label = f"turn {turn} " if turn is not None else ""
                    clamped_detail = (
                        f"episode wall budget {budget.wall_timeout_s:g}s exhausted "
                        f"during {turn_label}attempt {attempt} "
                        f"(remaining={max(0.0, remaining_after):.1f}s)"
                    )
                    retry_blocked = (attempt > 1) or (
                        has_executed_cells is not None and not has_executed_cells()
                    )
                    logger.warning(
                        "Stateless turn stopping cleanly: %s", clamped_detail
                    )
                    raise WallBudgetExhaustedError(
                        clamped_detail, retry_blocked=retry_blocked
                    ) from exc
            if capacity_err:
                cap_limit = budget.effective_max_capacity_retries()
                if cap_limit is not None and capacity_retries >= cap_limit:
                    record["exhausted"] = True
                    raise
                backoff_s = budget.compute_capacity_backoff_s(capacity_retries)
            else:
                if turn_retries >= budget.max_retries:
                    record["exhausted"] = True
                    raise
                backoff_s = budget.compute_backoff_s(turn_retries)

            wall_retry_detail = budget.check_retry_wall_budget(backoff_s, turn=turn)
            if wall_retry_detail is not None:
                logger.warning("Stateless turn stopping cleanly: %s", wall_retry_detail)
                raise WallBudgetExhaustedError(
                    wall_retry_detail, retry_blocked=True
                ) from exc

            if capacity_err:
                capacity_retries += 1
                if stats is not None:
                    stats.capacity_fast_retries += 1
            else:
                turn_retries += 1
            if stats is not None:
                stats.retries_used += 1
            record["backoff_s"] = round(backoff_s, 3)
            logger.warning(
                "Stateless turn%s %s failure on attempt %d (%s); retrying in %.2fs",
                f" {turn}" if turn is not None else "",
                "capacity" if capacity_err else "transient",
                attempt,
                record["error"],
                backoff_s,
            )
            if await wait_with_stop(backoff_s, budget.stop_event):
                raise asyncio.CancelledError from exc
            continue

        if stats is not None:
            stats.attempts.append(
                {
                    "turn": turn,
                    "attempt": attempt,
                    "status": "ok",
                    "retryable": False,
                    "error": None,
                    "elapsed_s": round(time.monotonic() - started, 4),
                }
            )
        return result


class AsyncTimeout:
    """Python 3.10-compatible async timeout context manager with ``.expired()``."""

    def __init__(self, delay: float | None) -> None:
        self._delay = delay
        self._expired = False
        self._timed_out = False
        self._cancelling_before = 0
        self._cancel_msg = f"AsyncTimeout:{id(self)}"
        self._task: asyncio.Task[Any] | None = None
        self._handle: asyncio.TimerHandle | None = None

    def expired(self) -> bool:
        """Return True iff the timeout expired and interrupted the managed block."""
        return self._expired

    async def __aenter__(self) -> AsyncTimeout:
        if self._delay is None:
            return self
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        self._task = task
        self._cancelling_before = (
            task.cancelling() if task is not None and hasattr(task, "cancelling") else 0
        )

        def _on_timeout() -> None:
            if task is None or task.done():
                return
            if (
                hasattr(task, "cancelling")
                and task.cancelling() > self._cancelling_before
            ):
                return
            if getattr(task, "_must_cancel", False):
                return
            self._timed_out = True
            task.cancel(self._cancel_msg)

        self._handle = loop.call_later(max(0.0, self._delay), _on_timeout)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> bool:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        if self._timed_out:
            if self._task is not None and hasattr(self._task, "uncancel"):
                uncancel_remaining = self._task.uncancel()
                if (
                    exc_type is asyncio.CancelledError
                    and uncancel_remaining <= self._cancelling_before
                ):
                    self._expired = True
                    raise asyncio.TimeoutError from exc_val
            elif (
                exc_type is asyncio.CancelledError
                and exc_val is not None
                and exc_val.args == (self._cancel_msg,)
            ):
                self._expired = True
                raise asyncio.TimeoutError from exc_val
        return False
