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

"""Unit tests for stateless error classification, backoff, RetryBudget, and async retries."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from rpent.planner.stateless.retry import (
    DEFAULT_RETRY_BACKOFFS_S,
    RetryBudget,
    RetryStats,
    WallBudgetExhaustedError,
    classify_error,
    is_transient_exception,
    retry_backoff_seconds,
    run_with_transient_retries,
    wait_with_stop,
)


class _StatusError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        response_status: int | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        if response_status is not None:
            self.response = SimpleNamespace(status_code=response_status)
        if body is not None:
            self.body = body


def test_classify_error_precedence_http_statuses_and_tokens() -> None:
    # Non-retryable 4xx (excluding 408/429) vs transient 408/429/5xx.
    for status in (400, 401, 403, 404, 422):
        assert classify_error({"status_code": status}) == "non_retryable"
        assert (
            classify_error(_StatusError("err", status_code=status)) == "non_retryable"
        )

    for status in (408, 429, 500, 502, 503, 504):
        assert classify_error({"http_status_code": status}) == "transient"
        assert (
            classify_error(_StatusError("err", response_status=status)) == "transient"
        )

    # Non-retryable ALWAYS takes precedence over transient hints.
    assert (
        classify_error(
            {"status_code": 401, "message": "server overloaded, stream disconnected"}
        )
        == "non_retryable"
    )
    assert (
        classify_error(
            {"status_code": 429, "message": "insufficient_quota: billing limit reached"}
        )
        == "non_retryable"
    )
    assert (
        classify_error(
            {"status_code": 503},
            "UsageLimitExceeded: you hit your usage limit; reconnecting",
        )
        == "non_retryable"
    )
    assert (
        classify_error(
            _StatusError(
                "stream disconnected",
                status_code=403,
                body={"detail": "forbidden"},
            )
        )
        == "non_retryable"
    )

    # Permanent auth / quota / model tokens.
    for msg in (
        "invalid_api_key provided",
        "Authentication failed for bearer token",
        "API key spend limit exceeded",
        "Quota exceeded for organization",
        "model_not_found: gpt-99",
        "HTTP status: 401",
        "403 Forbidden",
    ):
        assert classify_error(msg) == "non_retryable"

    # Transient tokens & HTTP status text patterns.
    for msg in (
        "model is overloaded right now",
        "Server at capacity, please retry",
        "response_stream_disconnected unexpectedly",
        "stream disconnected before completion",
        "429 Too Many Requests",
        "HTTP status code: 503",
        "502 Bad Gateway",
        "connection reset by peer",
        "request timed out",
    ):
        assert classify_error(msg) == "transient"

    # Unknown errors.
    assert classify_error("ValueError: bad schema field") == "unknown"


def test_is_transient_exception_handles_causes_builtins_and_control_exceptions() -> (
    None
):
    # Control / budget exceptions are never transient.
    assert is_transient_exception(asyncio.CancelledError()) is False
    assert is_transient_exception(KeyboardInterrupt()) is False
    assert is_transient_exception(SystemExit(1)) is False
    assert is_transient_exception(WallBudgetExhaustedError("out of wall time")) is False

    # Built-in timeout / connection errors fall back to transient when unknown.
    assert is_transient_exception(TimeoutError("slow")) is True
    assert is_transient_exception(asyncio.TimeoutError()) is True
    assert is_transient_exception(ConnectionResetError("reset")) is True
    assert is_transient_exception(ValueError("bad arg")) is False

    # Chained __cause__ signals are inspected.
    wrapper = RuntimeError("request failed")
    wrapper.__cause__ = _StatusError("upstream failure", status_code=503)
    assert is_transient_exception(wrapper) is True

    # Non-retryable cause overrides transient outer message.
    auth_wrapper = RuntimeError("stream disconnected")
    auth_wrapper.__cause__ = _StatusError("bad key", status_code=401)
    assert is_transient_exception(auth_wrapper) is False


def test_retry_backoff_seconds_bounds_and_jitter() -> None:
    assert retry_backoff_seconds(0, jitter=False) == DEFAULT_RETRY_BACKOFFS_S[0]
    assert retry_backoff_seconds(1, jitter=False) == DEFAULT_RETRY_BACKOFFS_S[1]
    assert retry_backoff_seconds(2, jitter=False) == DEFAULT_RETRY_BACKOFFS_S[2]
    assert retry_backoff_seconds(3, jitter=False) == DEFAULT_RETRY_BACKOFFS_S[3]
    # Clamps at last element when retry_index exceeds length.
    assert retry_backoff_seconds(10, jitter=False) == DEFAULT_RETRY_BACKOFFS_S[-1]
    # Negative retry_index clamps to 0.
    assert retry_backoff_seconds(-3, jitter=False) == DEFAULT_RETRY_BACKOFFS_S[0]

    # Empty backoffs_s uses exponential fallback capped at 240s.
    assert retry_backoff_seconds(0, backoffs_s=(), jitter=False) == 30.0
    assert retry_backoff_seconds(2, backoffs_s=(), jitter=False) == 120.0
    assert retry_backoff_seconds(5, backoffs_s=(), jitter=False) == 240.0

    # Non-positive delay returns 0.0.
    assert retry_backoff_seconds(0, backoffs_s=(0.0,), jitter=True) == 0.0

    # Jitter stays within [base, base + min(5.0, base * 0.25)].
    for _ in range(20):
        d_small = retry_backoff_seconds(0, backoffs_s=(4.0,), jitter=True)
        assert 4.0 <= d_small <= 5.0
        d_large = retry_backoff_seconds(0, backoffs_s=(60.0,), jitter=True)
        assert 60.0 <= d_large <= 65.0


def test_retry_budget_wall_gating_and_turn_timeout_clamping() -> None:
    # Unlimited wall budget returns turn_timeout_s directly.
    unlimited = RetryBudget(turn_timeout_s=120.0, wall_timeout_s=None)
    assert unlimited.min_attempt_budget_s == 0.0
    assert unlimited.remaining_wall_s() is None
    assert unlimited.compute_attempt_timeout_s(turn=1, attempt_index=1) == (120.0, None)
    assert unlimited.check_retry_wall_budget(60.0, turn=1) is None

    # Wall timeout clamps per-turn timeout when remaining_wall < turn_timeout_s.
    now = time.monotonic()
    clamped = RetryBudget(
        turn_timeout_s=600.0,
        wall_timeout_s=100.0,
        started=now - 20.0,  # ~80s remaining, min_attempt_budget_s=10s
    )
    assert clamped.min_attempt_budget_s == 10.0
    timeout_s, detail = clamped.compute_attempt_timeout_s(turn=2, attempt_index=1)
    assert detail is None
    assert timeout_s is not None
    assert 75.0 <= timeout_s <= 81.0

    # Retry check passes when remaining - backoff > min_attempt_budget_s, fails otherwise.
    assert clamped.check_retry_wall_budget(30.0, turn=2) is None
    retry_detail = clamped.check_retry_wall_budget(75.0, turn=2)
    assert retry_detail is not None
    assert "insufficient episode wall budget for retry on turn 2" in retry_detail

    # Wall budget at or below min_attempt_budget_s blocks new attempts.
    exhausted = RetryBudget(
        turn_timeout_s=600.0,
        wall_timeout_s=100.0,
        started=now - 95.0,  # ~5s remaining <= 10s min_attempt_budget_s
    )
    timeout_none, exhausted_detail = exhausted.compute_attempt_timeout_s(
        turn=3, attempt_index=2
    )
    assert timeout_none is None
    assert exhausted_detail is not None
    assert "exhausted before turn 3 attempt 2" in exhausted_detail


def test_run_with_transient_retries_succeeds_after_retries_and_tracks_stats() -> None:
    async def _run() -> None:
        calls = 0
        seen_timeouts: list[float | None] = []

        async def _op(attempt_timeout_s: float | None) -> str:
            nonlocal calls
            calls += 1
            seen_timeouts.append(attempt_timeout_s)
            if calls == 1:
                raise _StatusError("overloaded", status_code=503)
            if calls == 2:
                raise ConnectionError("stream disconnected")
            return "ok"

        budget = RetryBudget(
            turn_timeout_s=10.0,
            max_retries=3,
            backoffs_s=(0.0, 0.0),
            jitter=False,
        )
        stats = RetryStats()
        result = await run_with_transient_retries(
            _op, budget=budget, stats=stats, turn=1
        )
        assert result == "ok"
        assert calls == 3
        assert seen_timeouts == [10.0, 10.0, 10.0]
        assert stats.retries_used == 2
        assert [a["status"] for a in stats.attempts] == ["error", "error", "ok"]
        assert stats.attempts[0]["retryable"] is True
        assert stats.attempts[1]["retryable"] is True

    asyncio.run(_run())


def test_run_with_transient_retries_non_retryable_exhaustion_and_can_retry() -> None:
    async def _run() -> None:
        # Non-retryable error raises immediately on first attempt.
        calls_auth = 0

        async def _auth_fail(_: float | None) -> str:
            nonlocal calls_auth
            calls_auth += 1
            raise _StatusError("unauthorized", status_code=401)

        stats_auth = RetryStats()
        with pytest.raises(_StatusError, match="unauthorized"):
            await run_with_transient_retries(
                _auth_fail,
                budget=RetryBudget(max_retries=3, backoffs_s=(0.0,), jitter=False),
                stats=stats_auth,
                turn=0,
            )
        assert calls_auth == 1
        assert stats_auth.retries_used == 0
        assert stats_auth.attempts[0]["retryable"] is False

        # Transient error exhausting max_retries sets exhausted=True and re-raises.
        calls_exhaust = 0

        async def _always_503(_: float | None) -> str:
            nonlocal calls_exhaust
            calls_exhaust += 1
            raise _StatusError("service unavailable", status_code=503)

        stats_exhaust = RetryStats()
        with pytest.raises(_StatusError, match="service unavailable"):
            await run_with_transient_retries(
                _always_503,
                budget=RetryBudget(max_retries=2, backoffs_s=(0.0,), jitter=False),
                stats=stats_exhaust,
                turn=2,
            )
        assert calls_exhaust == 3
        assert stats_exhaust.retries_used == 2
        assert stats_exhaust.attempts[-1]["exhausted"] is True

        # can_retry=False suppresses retry even for transient error.
        calls_blocked = 0

        async def _transient_blocked(_: float | None) -> str:
            nonlocal calls_blocked
            calls_blocked += 1
            raise _StatusError("rate limit", status_code=429)

        with pytest.raises(_StatusError, match="rate limit"):
            await run_with_transient_retries(
                _transient_blocked,
                budget=RetryBudget(max_retries=3, backoffs_s=(0.0,), jitter=False),
                can_retry=lambda: False,
            )
        assert calls_blocked == 1

    asyncio.run(_run())


def test_run_with_transient_retries_wall_budget_exhaustion() -> None:
    async def _run() -> None:
        now = time.monotonic()

        # Wall budget exhausted before first attempt -> retry_blocked=False.
        budget_before = RetryBudget(
            turn_timeout_s=60.0,
            wall_timeout_s=100.0,
            started=now - 95.0,
            max_retries=2,
        )
        with pytest.raises(WallBudgetExhaustedError) as exc_before:
            await run_with_transient_retries(
                lambda _: asyncio.sleep(0),
                budget=budget_before,
                turn=0,
            )
        assert exc_before.value.retry_blocked is False

        # Wall budget insufficient for retry backoff -> retry_blocked=True.
        budget_retry = RetryBudget(
            turn_timeout_s=60.0,
            wall_timeout_s=100.0,
            started=now - 70.0,  # ~30s remaining, min_attempt=10s
            max_retries=2,
            backoffs_s=(25.0,),  # 30 - 25 = 5 <= 10 -> blocked
            jitter=False,
        )

        async def _fail_once(_: float | None) -> str:
            raise _StatusError("overloaded", status_code=503)

        with pytest.raises(WallBudgetExhaustedError) as exc_retry:
            await run_with_transient_retries(
                _fail_once,
                budget=budget_retry,
                turn=1,
            )
        assert exc_retry.value.retry_blocked is True

    asyncio.run(_run())


def test_stop_event_interrupts_wait_and_cancels_retry_loop() -> None:
    async def _run() -> None:
        # 1. Pre-set asyncio.Event cancels before attempt.
        pre_stop = asyncio.Event()
        pre_stop.set()
        called = False

        async def _should_not_run(_: float | None) -> str:
            nonlocal called
            called = True
            return "nope"

        with pytest.raises(asyncio.CancelledError):
            await run_with_transient_retries(
                _should_not_run,
                budget=RetryBudget(stop_event=pre_stop),
            )
        assert called is False

        # 2. asyncio.Event set during backoff wakes wait_with_stop promptly.
        async_stop = asyncio.Event()

        async def _trigger_async_stop() -> None:
            await asyncio.sleep(0.03)
            async_stop.set()

        async def _fail_transient(_: float | None) -> str:
            raise _StatusError("overloaded", status_code=503)

        started = time.monotonic()
        trigger = asyncio.create_task(_trigger_async_stop())
        with pytest.raises(asyncio.CancelledError):
            await run_with_transient_retries(
                _fail_transient,
                budget=RetryBudget(
                    max_retries=3,
                    backoffs_s=(10.0,),
                    jitter=False,
                    stop_event=async_stop,
                ),
            )
        await trigger
        assert time.monotonic() - started < 1.0

        # 3. threading.Event also interrupts wait_with_stop promptly.
        thread_stop = threading.Event()
        timer = threading.Timer(0.03, thread_stop.set)
        timer.start()
        try:
            t0 = time.monotonic()
            interrupted = await wait_with_stop(10.0, thread_stop)
            assert interrupted is True
            assert time.monotonic() - t0 < 1.0
        finally:
            timer.cancel()

    asyncio.run(_run())
