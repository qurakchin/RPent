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

from rpent.planner.stateless.compaction import (
    _is_capacity_error as compaction_is_capacity_error,
)
from rpent.planner.stateless.retry import (
    DEFAULT_RETRY_BACKOFFS_S,
    RetryBudget,
    RetryStats,
    WallBudgetExhaustedError,
    classify_error,
    is_capacity_error,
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


def test_capacity_backoff_defaults_and_scalar_override() -> None:
    default_budget = RetryBudget(jitter=False)
    assert default_budget.capacity_backoff_s is None
    assert default_budget.capacity_backoffs_s == DEFAULT_RETRY_BACKOFFS_S
    assert default_budget.compute_capacity_backoff_s(0) == 30.0
    assert default_budget.compute_capacity_backoff_s(1) == 60.0
    assert default_budget.compute_capacity_backoff_s(2) == 120.0
    assert default_budget.compute_capacity_backoff_s(3) == 240.0

    scalar_budget = RetryBudget(capacity_backoff_s=0.0, jitter=True)
    assert scalar_budget.compute_capacity_backoff_s(0) == 0.0
    assert scalar_budget.compute_capacity_backoff_s(3) == 0.0

    async def _run() -> None:
        calls = 0

        async def _op(_: float | None) -> str:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise RuntimeError("server at capacity")
            return "ok"

        stats = RetryStats()
        res = await run_with_transient_retries(
            _op,
            budget=RetryBudget(capacity_backoff_s=0.0, max_capacity_retries=3),
            stats=stats,
            is_capacity_error=lambda exc: "at capacity" in str(exc),
        )
        assert res == "ok"
        assert stats.capacity_fast_retries == 2

    asyncio.run(_run())


def test_clamped_wall_timeout_reports_wall_budget_exhausted() -> None:
    async def _run() -> None:
        now = time.monotonic()
        # wall_timeout_s=0.2s, min_attempt_budget_s=0.02s, turn_timeout_s=10.0s
        # Attempt timeout is clamped to ~0.2s; sleeping 1.0s hits wall timeout.
        budget = RetryBudget(
            turn_timeout_s=10.0,
            wall_timeout_s=0.15,
            started=now,
            max_retries=3,
            backoffs_s=(0.0,),
            jitter=False,
        )

        async def _slow(_: float | None) -> str:
            await asyncio.sleep(1.0)
            return "never"

        stats = RetryStats()
        with pytest.raises(WallBudgetExhaustedError) as exc_info:
            await run_with_transient_retries(_slow, budget=budget, stats=stats, turn=1)
        assert exc_info.value.retry_blocked is False
        assert exc_info.value.stop_reason == "wall_budget_exhausted"
        assert stats.attempts[-1].get("clamped_wall") is True

    asyncio.run(_run())


def test_build_stop_info_categories_and_handoff_defaults() -> None:
    from rpent.planner.base import PlannerResult, exploration_handoff
    from rpent.planner.stateless.artifacts import build_stop_info
    from rpent.planner.stop import STOP_CATEGORIES

    for reason, expected_cat, expected_delivery, expected_certain in (
        ("finish", "finish", True, True),
        ("finish_requested", "finish", True, True),
        ("native_task_success", "finish", True, True),
        ("model_output", "completed", True, True),
        ("model_returned_without_code", "error", False, True),
        ("wall_budget_exhausted", "timeout", True, True),
        ("timeout", "timeout", True, True),
        ("response_truncated", "budget", True, True),
        ("environment_terminal", "budget", True, True),
        ("step_budget", "budget", True, True),
        ("cell_budget", "budget", True, True),
        ("request_limit", "budget", True, True),
        ("retry_wall_budget_exhausted", "error", False, True),
        ("host_error", "error", False, True),
        ("planner_error", "error", False, True),
        ("execution_state_unknown", "error", False, False),
        ("cancelled", "cancelled", True, True),
        ("token_window_exceeded", "budget", True, True),
        ("tool_limit", "budget", True, True),
    ):
        info = build_stop_info(reason=reason)
        assert info["category"] in STOP_CATEGORIES
        assert info["category"] == expected_cat
        assert info["result_delivery_complete"] is expected_delivery
        assert info["execution_certain"] is expected_certain
        assert info["allow_new_session"] is False
        assert info["cleanup_complete"] is True
        assert info["process_interrupted"] is False
        assert "error_preceded_cancel" not in info

        handoff = exploration_handoff(PlannerResult(stop_info=info))
        assert handoff == "stop"

    # Explicit allow_new_session=True is still honored when caller requests it.
    explicit_allow = build_stop_info(
        reason="wall_budget_exhausted", allow_new_session=True
    )
    assert explicit_allow["allow_new_session"] is True
    assert exploration_handoff(PlannerResult(stop_info=explicit_allow)) == "recover"

    # execution_state_unknown forces execution_certain=False even if True is passed.
    unknown_state = build_stop_info(
        reason="execution_state_unknown", execution_certain=True
    )
    assert unknown_state["execution_certain"] is False

    # process_interrupted=True forces result_delivery_complete=False even if True is passed.
    flagged = build_stop_info(
        reason="cancelled",
        result_delivery_complete=True,
        process_interrupted=True,
        error_preceded_cancel=True,
    )
    assert flagged["process_interrupted"] is True
    assert flagged["result_delivery_complete"] is False
    assert flagged["error_preceded_cancel"] is True


def test_run_with_transient_retries_enforce_outer_timeout_false_and_non_retryable_precedence() -> (
    None
):
    class _PostAcceptTimeoutError(TimeoutError):
        def __init__(self, message: str) -> None:
            super().__init__(message)
            self.cleanup_incomplete = True

    async def _run() -> None:
        now = time.monotonic()
        budget = RetryBudget(
            turn_timeout_s=10.0,
            wall_timeout_s=0.1,
            started=now,
            max_retries=3,
            backoffs_s=(0.0,),
            jitter=False,
        )
        seen_timeouts: list[float | None] = []

        async def _post_accept_op(attempt_timeout_s: float | None) -> str:
            seen_timeouts.append(attempt_timeout_s)
            # Sleep slightly longer than attempt_timeout_s; with enforce_outer_timeout=False
            # asyncio.wait_for must NOT preempt this coroutine.
            await asyncio.sleep(0.15)
            raise _PostAcceptTimeoutError("post-accept timeout with incomplete cleanup")

        with pytest.raises(_PostAcceptTimeoutError, match="incomplete cleanup"):
            await run_with_transient_retries(
                _post_accept_op,
                budget=budget,
                turn=1,
                is_retryable=lambda exc: not getattr(exc, "cleanup_incomplete", False),
                enforce_outer_timeout=False,
            )
        assert len(seen_timeouts) == 1
        assert seen_timeouts[0] is not None and seen_timeouts[0] > 0

    asyncio.run(_run())


def test_clamped_wall_timeout_respects_has_executed_cells() -> None:
    async def _run() -> None:
        # 0 cells executed -> retry_blocked=True (retry_wall_budget_exhausted).
        budget_zero = RetryBudget(
            turn_timeout_s=10.0,
            wall_timeout_s=0.12,
            started=time.monotonic(),
            max_retries=3,
            backoffs_s=(0.0,),
            jitter=False,
        )

        async def _slow(_: float | None) -> str:
            await asyncio.sleep(1.0)
            return "never"

        with pytest.raises(WallBudgetExhaustedError) as exc_zero:
            await run_with_transient_retries(
                _slow,
                budget=budget_zero,
                turn=0,
                has_executed_cells=lambda: False,
            )
        assert exc_zero.value.retry_blocked is True
        assert exc_zero.value.stop_reason == "retry_wall_budget_exhausted"

        # >=1 cells executed -> retry_blocked=False (wall_budget_exhausted).
        budget_nonzero = RetryBudget(
            turn_timeout_s=10.0,
            wall_timeout_s=0.12,
            started=time.monotonic(),
            max_retries=3,
            backoffs_s=(0.0,),
            jitter=False,
        )
        with pytest.raises(WallBudgetExhaustedError) as exc_nonzero:
            await run_with_transient_retries(
                _slow,
                budget=budget_nonzero,
                turn=1,
                has_executed_cells=lambda: True,
            )
        assert exc_nonzero.value.retry_blocked is False
        assert exc_nonzero.value.stop_reason == "wall_budget_exhausted"

    asyncio.run(_run())


def test_clamped_wall_timeout_on_retry_attempt_sets_retry_blocked() -> None:
    async def _run() -> None:
        calls = 0

        async def _transient_then_timeout(_: float | None) -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _StatusError("overloaded", status_code=503)
            await asyncio.sleep(1.0)
            return "never"

        budget = RetryBudget(
            turn_timeout_s=10.0,
            wall_timeout_s=0.12,
            started=time.monotonic(),
            max_retries=3,
            backoffs_s=(0.0,),
            jitter=False,
        )
        stats = RetryStats()
        with pytest.raises(WallBudgetExhaustedError) as exc_info:
            await run_with_transient_retries(
                _transient_then_timeout,
                budget=budget,
                stats=stats,
                turn=1,
                has_executed_cells=lambda: True,
            )
        assert calls == 2
        assert exc_info.value.retry_blocked is True
        assert exc_info.value.stop_reason == "retry_wall_budget_exhausted"
        assert stats.attempts[-1].get("clamped_wall") is True

    asyncio.run(_run())


def test_unbounded_capacity_retries_capped_when_wall_timeout_is_none() -> None:
    from rpent.planner.stateless.retry import DEFAULT_UNBOUNDED_CAPACITY_RETRIES

    unbounded_budget = RetryBudget(
        wall_timeout_s=None,
        max_capacity_retries=None,
        capacity_backoff_s=0.0,
        jitter=False,
    )
    assert (
        unbounded_budget.effective_max_capacity_retries()
        == DEFAULT_UNBOUNDED_CAPACITY_RETRIES
    )

    wall_bounded_budget = RetryBudget(
        wall_timeout_s=60.0,
        max_capacity_retries=None,
        capacity_backoff_s=0.0,
    )
    assert wall_bounded_budget.effective_max_capacity_retries() is None

    async def _run() -> None:
        calls = 0

        async def _always_at_capacity(_: float | None) -> str:
            nonlocal calls
            calls += 1
            raise RuntimeError("503 server at capacity")

        stats = RetryStats()
        with pytest.raises(RuntimeError, match="at capacity"):
            await run_with_transient_retries(
                _always_at_capacity,
                budget=unbounded_budget,
                stats=stats,
                turn=1,
                is_capacity_error=lambda exc: "at capacity" in str(exc),
            )
        assert calls == DEFAULT_UNBOUNDED_CAPACITY_RETRIES + 1
        assert stats.capacity_fast_retries == DEFAULT_UNBOUNDED_CAPACITY_RETRIES
        assert stats.attempts[-1].get("exhausted") is True

    asyncio.run(_run())


def test_clamped_wall_detects_wrapped_sdk_timeout_errors() -> None:
    class _FakeReadTimeout(Exception):
        pass

    class _FakeModelAPIError(Exception):
        pass

    async def _run() -> None:
        async def _wrapped_timeout(_: float | None) -> str:
            await asyncio.sleep(0.11)
            try:
                raise _FakeReadTimeout("socket read failed")
            except _FakeReadTimeout as cause:
                raise _FakeModelAPIError("upstream error") from cause

        budget = RetryBudget(
            turn_timeout_s=10.0,
            wall_timeout_s=0.12,
            started=time.monotonic(),
            max_retries=3,
            backoffs_s=(0.0,),
            jitter=False,
        )
        stats = RetryStats()
        with pytest.raises(WallBudgetExhaustedError) as exc_info:
            await run_with_transient_retries(
                _wrapped_timeout,
                budget=budget,
                stats=stats,
                turn=1,
                enforce_outer_timeout=False,
                is_retryable=lambda _exc: True,
                has_executed_cells=lambda: True,
            )
        assert exc_info.value.retry_blocked is False
        assert exc_info.value.stop_reason == "wall_budget_exhausted"
        assert stats.attempts[-1].get("clamped_wall") is True

    asyncio.run(_run())


def test_extract_error_signals_tracks_context_suppress_and_cycles() -> None:
    # Implicit __context__ (not suppressed) is inspected for error classification.
    try:
        try:
            raise _StatusError("rate limited", status_code=429)
        except _StatusError:
            raise RuntimeError("wrapper without explicit cause")
    except RuntimeError as exc:
        assert exc.__cause__ is None
        assert exc.__context__ is not None
        assert classify_error(exc) == "transient"
        assert is_transient_exception(exc) is True

    # Non-retryable __context__ takes precedence over transient outer message.
    try:
        try:
            raise _StatusError("invalid key", status_code=401)
        except _StatusError:
            raise RuntimeError("stream disconnected")
    except RuntimeError as exc:
        assert classify_error(exc) == "non_retryable"
        assert is_transient_exception(exc) is False

    # Suppressed __context__ (`raise ... from None`) is NOT inspected.
    try:
        try:
            raise _StatusError("upstream 503", status_code=503)
        except _StatusError:
            raise ValueError("local validation error") from None
    except ValueError as exc:
        assert exc.__suppress_context__ is True
        assert classify_error(exc) == "unknown"
        assert is_transient_exception(exc) is False

    # Cyclic __cause__ / __context__ references terminate safely without recursion error.
    a = RuntimeError("outer")
    b = RuntimeError("inner")
    a.__cause__ = b
    b.__context__ = a
    assert classify_error(a) == "unknown"


def test_run_with_transient_retries_respects_max_backoff_deadline_s() -> None:
    async def _run() -> None:
        # When next backoff would exceed max_backoff_deadline_s, fail fast without sleeping.
        attempts = 0

        async def _always_transient(_timeout: float | None) -> str:
            nonlocal attempts
            attempts += 1
            raise ConnectionResetError("temporary drop")

        budget = RetryBudget(
            turn_timeout_s=10.0,
            wall_timeout_s=None,
            max_retries=3,
            backoffs_s=(5.0,),
            jitter=False,
        )
        stats = RetryStats()
        started = time.monotonic()
        with pytest.raises(ConnectionResetError):
            await run_with_transient_retries(
                _always_transient,
                budget=budget,
                stats=stats,
                turn=1,
                max_backoff_deadline_s=started + 0.2,
            )
        elapsed_s = time.monotonic() - started
        assert attempts == 1
        assert elapsed_s < 0.5
        assert stats.retries_used == 0
        assert stats.attempts[-1].get("exhausted") is True

        # When backoff fits comfortably before max_backoff_deadline_s, retry succeeds.
        retry_attempts = 0

        async def _fail_once(_timeout: float | None) -> str:
            nonlocal retry_attempts
            retry_attempts += 1
            if retry_attempts == 1:
                raise ConnectionResetError("temporary drop")
            return "recovered"

        ok_budget = RetryBudget(
            turn_timeout_s=10.0,
            wall_timeout_s=None,
            max_retries=3,
            backoffs_s=(0.01,),
            jitter=False,
        )
        ok_stats = RetryStats()
        out = await run_with_transient_retries(
            _fail_once,
            budget=ok_budget,
            stats=ok_stats,
            turn=1,
            max_backoff_deadline_s=time.monotonic() + 5.0,
        )
        assert out == "recovered"
        assert retry_attempts == 2
        assert ok_stats.retries_used == 1

    asyncio.run(_run())


def test_is_capacity_error_traverses_context_and_respects_non_retryable() -> None:
    """R5-04: is_capacity_error walks __context__ (unless suppressed) and respects non_retryable."""
    # Implicit __context__ (raised inside except without `from`) carries capacity message.
    try:
        try:
            raise _StatusError("503 server is at capacity", status_code=503)
        except _StatusError:
            raise RuntimeError("outer wrapper without explicit cause")
    except RuntimeError as exc:
        assert exc.__cause__ is None
        assert exc.__context__ is not None
        assert is_capacity_error(exc) is True
        assert compaction_is_capacity_error(exc) is True

    # Suppressed __context__ (`raise ... from None`) is not treated as capacity error.
    try:
        try:
            raise _StatusError("server is at capacity", status_code=503)
        except _StatusError:
            raise ValueError("local error") from None
    except ValueError as exc:
        assert is_capacity_error(exc) is False
        assert compaction_is_capacity_error(exc) is False

    # Non-retryable error takes precedence over capacity tokens.
    try:
        try:
            raise _StatusError("server is at capacity", status_code=401)
        except _StatusError:
            raise RuntimeError("auth failure")
    except RuntimeError as exc:
        assert is_capacity_error(exc) is False
        assert compaction_is_capacity_error(exc) is False

    # Supported capacity phrases.
    for msg in (
        "Model is at capacity, retry later",
        "Capacity exceeded for region",
        "Service over capacity",
        "The server is overloaded right now",
    ):
        assert is_capacity_error(RuntimeError(msg)) is True


def test_async_timeout_python310_compat_behavior() -> None:
    """R9-01: AsyncTimeout works on Python 3.10+ with accurate .expired() semantics."""
    from rpent.planner.stateless.retry import AsyncTimeout

    async def _run() -> None:
        # 1. Expires on slow coroutine.
        cm_expired = AsyncTimeout(0.03)
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            async with cm_expired:
                await asyncio.sleep(0.5)
        assert cm_expired.expired() is True

        # 2. Fast coroutine finishes cleanly; not expired.
        cm_ok = AsyncTimeout(1.0)
        async with cm_ok:
            await asyncio.sleep(0.0)
        assert cm_ok.expired() is False

        # 3. Inner TimeoutError before deadline does not mark expired.
        cm_inner = AsyncTimeout(1.0)
        with pytest.raises(TimeoutError):
            async with cm_inner:
                raise TimeoutError("inner rpc timeout")
        assert cm_inner.expired() is False

        # 4. External cancellation propagates as CancelledError and does not mark expired.
        cm_cancel = AsyncTimeout(1.0)

        async def _cancellable() -> None:
            async with cm_cancel:
                await asyncio.sleep(0.5)

        task = asyncio.create_task(_cancellable())
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cm_cancel.expired() is False

        # 5. None delay is a no-op.
        cm_none = AsyncTimeout(None)
        async with cm_none:
            await asyncio.sleep(0.0)
        assert cm_none.expired() is False

    asyncio.run(_run())


def test_classify_error_400_404_405_422_text_with_timeout_is_non_retryable() -> None:
    """R13-11: text-only 400/404/405/422 errors mentioning 'timeout' are non_retryable."""
    for msg in (
        "HTTP 400 Bad Request: invalid timeout parameter",
        "status code: 404 not found while fetching timeout config",
        "405 Method Not Allowed (timeout)",
        "HTTP 422 Unprocessable Entity: timeout must be positive",
    ):
        assert classify_error(msg) == "non_retryable", msg


def test_run_with_transient_retries_cancel_exceptions_records_cancelled() -> None:
    """R13-02: cancel_exceptions (e.g. RunCancelled) are recorded as status='cancelled'."""
    from pydantic_ai import RunCancelled

    async def _run() -> None:
        budget = RetryBudget(
            turn_timeout_s=10.0,
            wall_timeout_s=None,
            max_retries=2,
            backoffs_s=(0.0,),
            jitter=False,
        )
        stats = RetryStats()

        async def _cancel_op(_timeout: float | None) -> str:
            raise RunCancelled("dashboard interrupted")

        with pytest.raises(RunCancelled):
            await run_with_transient_retries(
                _cancel_op,
                budget=budget,
                stats=stats,
                turn=1,
                cancel_exceptions=(RunCancelled,),
            )

        assert len(stats.attempts) == 1
        assert stats.attempts[0]["status"] == "cancelled"
        assert stats.attempts[0]["retryable"] is False

    asyncio.run(_run())


def test_run_with_transient_retries_timeout_while_stopped_raises_cancelled() -> None:
    """R16-01: TimeoutError racing with stop_event converts to CancelledError with status='cancelled'."""

    async def _run() -> None:
        stop_event = asyncio.Event()
        budget = RetryBudget(
            turn_timeout_s=0.05,
            wall_timeout_s=None,
            max_retries=2,
            backoffs_s=(0.0,),
            jitter=False,
            stop_event=stop_event,
        )
        stats = RetryStats()

        async def _timeout_and_stop(_timeout: float | None) -> str:
            stop_event.set()
            raise asyncio.TimeoutError("same-tick timeout")

        with pytest.raises(asyncio.CancelledError):
            await run_with_transient_retries(
                _timeout_and_stop,
                budget=budget,
                stats=stats,
                turn=1,
            )

        assert len(stats.attempts) == 1
        assert stats.attempts[0]["status"] == "cancelled"
        assert stats.attempts[0]["retryable"] is False

    asyncio.run(_run())


def test_retry_budget_rejects_invalid_backoff_values() -> None:
    """R16-09: RetryBudget validates backoffs_s, capacity_backoffs_s, and capacity_backoff_s."""
    for bad in (float("nan"), float("inf"), float("-inf"), -0.1, True, False, "1.0"):
        with pytest.raises(ValueError, match="backoffs_s"):
            RetryBudget(backoffs_s=(bad,))  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="capacity_backoffs_s"):
            RetryBudget(capacity_backoffs_s=(bad,))  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="capacity_backoff_s"):
            RetryBudget(capacity_backoff_s=bad)  # type: ignore[arg-type]
