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

"""Contract tests for ``_ToolGate``, ``_CodeCellDriver``, and ``ContextPlanner``."""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager as _contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rpent.code_policy.runtime import MAX_SOURCE_BYTES
from rpent.planner._watchers import _start_input_queue_watcher, _stop_watcher
from rpent.planner.backends.base import BackendResult
from rpent.planner.base import PlannerCancellation
from rpent.planner.code_cell_driver import _CodeCellDriver
from rpent.planner.context.types import ToolCallPart
from rpent.planner.context_planner import ContextPlanner
from rpent.planner.gate import _ToolGate, validate_program
from rpent.tools.base import ToolResult, tool

from .conftest import DummyRobotToolkit, ScriptedBackend, make_policy_tools


def _make_planner(
    backend: ScriptedBackend,
    **driver_kwargs: Any,
) -> ContextPlanner:
    return ContextPlanner(backend, _CodeCellDriver(**driver_kwargs))


def test_validate_program_and_tool_gate_single_cell_invariants(
    unsandboxed_worker: Path,
) -> None:
    assert validate_program({"code": "x = 1"}) == "x = 1"
    for bad, exc_type in (
        ("not_dict", ValueError),
        ({}, ValueError),
        ({"code": "x=1", "extra": 2}, ValueError),
        ({"code": 123}, TypeError),
        ({"code": ""}, ValueError),
        ({"code": "a" * (MAX_SOURCE_BYTES + 1)}, ValueError),
        ({"code": "def broken(:"}, SyntaxError),
    ):
        with pytest.raises(exc_type):
            validate_program(bad)

    tools = make_policy_tools(unsandboxed_worker / "gate")
    try:
        gate = _ToolGate(tools)
        gate.begin_turn(turn=1, next_cell_index=1)

        # Unknown tool is rejected without closing gate.
        unknown, end = gate.handle(ToolCallPart("c0", "unknown", {}))
        assert unknown.is_error and end is False

        # Syntax error is rejected and keeps gate open.
        bad_res, end = gate.handle(ToolCallPart("c1", "python", {"code": "if:"}))
        assert bad_res.is_error and end is False and gate.accepted_cell is None

        # Valid submission closes the gate and ends turn; second call is rejected.
        ok_res, end = gate.handle(ToolCallPart("c2", "python", {"code": "x = 1"}))
        assert not ok_res.is_error and end is True
        assert gate.accepted_code == "x = 1"

        dup_res, end2 = gate.handle(ToolCallPart("c3", "python", {"code": "x = 2"}))
        assert dup_res.is_error and end2 is False

        # attach_accepted_capture cancels stale handle immediately after abort.
        gate.abort_accepted_capture()
        finished: list[str] = []
        fake_cap = SimpleNamespace(
            finished=False, finish=lambda status: finished.append(status)
        )
        gate.attach_accepted_capture(fake_cap, expected_turn=1)
        assert finished == ["cancelled"]
    finally:
        tools.close()


def test_context_planner_multi_turn_finish_and_stats(
    unsandboxed_worker: Path,
) -> None:
    robot = DummyRobotToolkit()
    tools = make_policy_tools(unsandboxed_worker / "happy", robot)
    backend = ScriptedBackend(
        [
            BackendResult(
                accepted_code="memo['dx'] = 0.1\nrobo.move(dx=0.2)",
                text="first move",
                usage={
                    "input_tokens": 100,
                    "cached_input_tokens": 20,
                    "output_tokens": 30,
                    "requests": 1,
                },
            ),
            BackendResult(
                accepted_code="robo.move(dx=memo['dx'])\nrobo.finish(status='done', summary='all set')",
                usage={
                    "input_tokens": 150,
                    "cached_input_tokens": 80,
                    "output_tokens": 40,
                    "requests": 1,
                },
            ),
        ]
    )
    try:
        res = _make_planner(backend).solve(
            system_prompt="Rules.",
            user_message="Move and finish.",
            toolkit=tools,
            max_turns=5,
        )
    finally:
        tools.close()

    assert robot.moves == [0.2, 0.1]
    assert res.stop_reason == "finish"
    assert res.finish_result == {
        "_finish": True,
        "status": "done",
        "summary": "all set",
    }
    assert res.error is None
    assert res.stats["cells_executed"] == 2
    assert res.stats["act_calls"] == 3
    assert res.stop_info is not None
    assert res.stop_info["category"] == "finish"


def test_context_planner_stop_reasons_limit_no_code_and_truncation(
    unsandboxed_worker: Path,
) -> None:
    # 1. max_turns reached -> request_limit.
    tools1 = make_policy_tools(unsandboxed_worker / "limit")
    try:
        res1 = _make_planner(
            ScriptedBackend([BackendResult(accepted_code="robo.move(dx=0.1)")] * 3)
        ).solve(system_prompt="Rules.", user_message="Go.", toolkit=tools1, max_turns=2)
    finally:
        tools1.close()
    assert res1.stop_reason == "request_limit" and res1.stats["cells_executed"] == 2

    # 2. Repeated no_code exhausts max_no_code_retries -> no_code_budget.
    tools2 = make_policy_tools(unsandboxed_worker / "nocode")
    try:
        res2 = _make_planner(
            ScriptedBackend([BackendResult(text="just thinking")] * 4),
            max_no_code_retries=1,
        ).solve(system_prompt="Rules.", user_message="Go.", toolkit=tools2, max_turns=5)
    finally:
        tools2.close()
    assert res2.stop_reason == "no_code_budget"

    # 3. Truncated no-code retries propagate stop_reason='response_truncated'.
    tools3 = make_policy_tools(unsandboxed_worker / "trunc_retry")
    try:
        trunc_res = _make_planner(
            ScriptedBackend(
                [
                    BackendResult(
                        no_code_reason="response_truncated",
                        error="model response truncated",
                    )
                ]
                * 4
            ),
            max_no_code_retries=1,
        ).solve(
            system_prompt="Rules.",
            user_message="Go.",
            toolkit=tools3,
            max_turns=3,
        )
        assert trunc_res.stop_reason == "response_truncated"
    finally:
        tools3.close()


def test_context_planner_cancellation_returns_cancelled_without_cancelling_outer_task(
    unsandboxed_worker: Path,
) -> None:
    # 1. PlannerCancellation.cancel() returns PlannerResult(stop_reason="cancelled")
    #    through ContextPlanner.solve() without cancelling the outer task.
    entered = threading.Event()
    cancellation = PlannerCancellation()

    async def _blocking_turn(**kwargs: Any) -> BackendResult:
        entered.set()
        await asyncio.sleep(10.0)
        return BackendResult(accepted_code="x = 1")

    tools = make_policy_tools(unsandboxed_worker / "cancel_ext")
    canceller = threading.Thread(
        target=lambda: entered.wait(timeout=5.0) and cancellation.cancel(),
        daemon=True,
    )
    try:
        canceller.start()
        res = _make_planner(ScriptedBackend([_blocking_turn])).solve(
            system_prompt="Rules.",
            user_message="Go.",
            toolkit=tools,
            max_turns=3,
            cancellation=cancellation,
        )
    finally:
        canceller.join(timeout=2.0)
        tools.close()

    assert res.stop_reason == "cancelled"
    assert res.stop_info is not None
    assert res.stop_info["process_interrupted"] is True

    # 2. Input queue watcher cancels on '/interrupt <message>' (prefix token match).
    cancelled = threading.Event()
    in_q: queue.Queue[str | None] = queue.Queue()
    in_q.put("/interrupt stop right now")
    w_stop, w_thread = _start_input_queue_watcher(
        in_q, stop_event=threading.Event(), on_cancel=cancelled.set
    )
    try:
        assert cancelled.wait(timeout=1.0)
    finally:
        _stop_watcher(w_stop, w_thread)

    # 3. ContextPlanner.solve() driven from input_queue /interrupt returns cancelled.
    tools_q = make_policy_tools(unsandboxed_worker / "cancel_q")
    in_q2: queue.Queue[str | None] = queue.Queue()
    in_q2.put("/interrupt")

    async def _slow_turn(**kwargs: Any) -> BackendResult:
        await asyncio.sleep(5.0)
        return BackendResult(accepted_code="x = 1")

    try:
        res_q = _make_planner(ScriptedBackend([_slow_turn])).solve(
            system_prompt="Rules.",
            user_message="Go.",
            toolkit=tools_q,
            max_turns=3,
            input_queue=in_q2,
            cancellation=PlannerCancellation(),
        )
    finally:
        tools_q.close()
    assert res_q.stop_reason == "cancelled"


def test_context_planner_dashboard_watcher_cancels_inflight_turn(
    unsandboxed_worker: Path,
) -> None:
    dash_events: list[str] = []
    interrupt_ready = threading.Event()

    class _FakeDashboardInteraction:
        planner_activity = "idle"
        interaction_version = 1
        task_replacement_requested = False

        def __init__(self) -> None:
            self._claimed = False

        def set_planner_activity(self, activity: str, *, accepting_input: bool) -> None:
            dash_events.append(f"activity:{activity}:{accepting_input}")

        def claim_interrupt_request(self) -> bool:
            if interrupt_ready.is_set() and not self._claimed:
                self._claimed = True
                dash_events.append("claimed")
                return True
            return False

        def wait_for_interaction_change(self, version: int, *, timeout: float) -> int:
            if interrupt_ready.wait(timeout=timeout):
                return version + 1
            return version

        def complete_interrupt(self, *, error: str | None = None) -> None:
            dash_events.append(f"complete_interrupt:{error}")

        def seal_interaction(self) -> None:
            dash_events.append("sealed")

    async def _blocking_turn(**kwargs: Any) -> BackendResult:
        interrupt_ready.set()
        await asyncio.sleep(5.0)
        return BackendResult(accepted_code="x = 1")

    dash_tools = make_policy_tools(unsandboxed_worker / "dash_cancel")
    try:
        res_d = _make_planner(ScriptedBackend([_blocking_turn])).solve(
            system_prompt="Rules.",
            user_message="Go.",
            toolkit=dash_tools,
            max_turns=3,
            dashboard_interaction=_FakeDashboardInteraction(),  # type: ignore[arg-type]
        )
        assert res_d.stop_reason == "cancelled"
        assert "claimed" in dash_events
    finally:
        dash_tools.close()


@_contextmanager
def _patched_tools(root: Path):
    tools = make_policy_tools(root)
    orig_exec, orig_cancel = tools.execute_tool, tools.cancel_active_and_wait
    try:
        yield tools
    finally:
        tools.execute_tool = orig_exec  # type: ignore[method-assign]
        tools.cancel_active_and_wait = orig_cancel  # type: ignore[method-assign]
        tools.close()


def test_execute_python_cell_safely_calls_on_cleanup_error_on_cancel_error(
    unsandboxed_worker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rpent.planner import policy_tools as policy_tools_mod

    with _patched_tools(unsandboxed_worker / "cell_drain_cancel") as tools:
        entered, release, errors = asyncio.Event(), threading.Event(), []
        loop: asyncio.AbstractEventLoop

        async def _cancelling_drain(_fn: Any) -> None:
            release.set()
            raise asyncio.CancelledError

        async def _run() -> None:
            nonlocal loop
            loop = asyncio.get_running_loop()
            tools.execute_tool = lambda _n, _a: (
                loop.call_soon_threadsafe(entered.set),
                release.wait(timeout=2.0),
                ToolResult(data={}),
            )[2]  # type: ignore[method-assign]
            monkeypatch.setattr(policy_tools_mod, "cancel_and_wait", _cancelling_drain)
            task = asyncio.create_task(
                policy_tools_mod._execute_python_cell_safely(
                    tools, "x = 1", on_cleanup_error=lambda: errors.append(True)
                )
            )
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        try:
            asyncio.run(_run())
            assert errors == [True]
        finally:
            release.set()


def test_readonly_interrupted_cell_halts_immediately_without_extra_turn(
    unsandboxed_worker: Path,
) -> None:
    """A readonly-interrupted cell halts cleanly via solve() without a second turn."""

    class _BlockingReadonlyRobot(DummyRobotToolkit):
        def __init__(self) -> None:
            self.entered = threading.Event()
            super().__init__()
            self.add_tool(self.wait_state)

        @tool(readonly=True)
        def wait_state(self) -> ToolResult:
            self.entered.set()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                self.raise_if_cancelled()
                time.sleep(0.01)
            raise RuntimeError("wait_state was not cancelled")

    robot = _BlockingReadonlyRobot()
    tools = make_policy_tools(unsandboxed_worker / "ro_interrupt", robot)
    backend = ScriptedBackend(
        [
            BackendResult(accepted_code="robo.wait_state()"),
            BackendResult(
                accepted_code="robo.finish(status='done', summary='should not run')"
            ),
        ]
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(
                _make_planner(backend).solve,
                system_prompt="Rules.",
                user_message="Go.",
                toolkit=tools,
                max_turns=3,
            )
            assert robot.entered.wait(timeout=5.0)
            tools.cancel_active_and_wait()
            result = fut.result(timeout=10.0)

        assert tools.execution_uncertain is False
        assert result.stop_reason == "cancelled"
        assert result.stop_info is not None
        assert result.stop_info["execution_certain"] is True
        assert len(backend.requests_seen) == 1
        assert tools.finish_result is None
    finally:
        tools.close()


def test_driver_handles_observation_native_finish_cancelled_and_error(
    unsandboxed_worker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression tests (F2/F6): observation terminal flags halt before backend submit."""
    from rpent.planner.context.types import ObservationSnapshot

    # 1. native_finish halts immediately with finish_result and zero backend calls.
    tools_nf = make_policy_tools(unsandboxed_worker / "obs_native_finish")
    backend_nf = ScriptedBackend([])
    monkeypatch.setattr(
        "rpent.planner.code_cell_driver.collect_observation",
        lambda _tk, *, no_images=False: ObservationSnapshot(
            state=None,
            text="",
            native_finish={"status": "success", "summary": "native done"},
            native_stop_reason="native_task_success",
        ),
    )
    try:
        res_nf = _make_planner(backend_nf).solve(
            system_prompt="Rules.",
            user_message="Go.",
            toolkit=tools_nf,
            max_turns=3,
        )
        assert res_nf.stop_reason == "native_task_success"
        assert res_nf.finish_result == {
            "status": "success",
            "summary": "native done",
        }
        assert backend_nf.requests_seen == []
    finally:
        tools_nf.close()

    # 2. snapshot.cancelled halts with cancelled.
    tools_c = make_policy_tools(unsandboxed_worker / "obs_cancelled")
    backend_c = ScriptedBackend([])
    monkeypatch.setattr(
        "rpent.planner.code_cell_driver.collect_observation",
        lambda _tk, *, no_images=False: ObservationSnapshot(
            state=None,
            text="",
            cancelled=True,
            execution_uncertain=True,
        ),
    )
    try:
        res_c = _make_planner(backend_c).solve(
            system_prompt="Rules.",
            user_message="Go.",
            toolkit=tools_c,
            max_turns=3,
        )
        assert res_c.stop_reason == "cancelled"
        assert res_c.stop_info["execution_certain"] is False
        assert res_c.stop_info["process_interrupted"] is True
        assert backend_c.requests_seen == []
    finally:
        tools_c.close()

    # 3. snapshot.is_error with execution_uncertain halts with execution_state_unknown.
    tools_err = make_policy_tools(unsandboxed_worker / "obs_err")
    backend_err = ScriptedBackend([])
    monkeypatch.setattr(
        "rpent.planner.code_cell_driver.collect_observation",
        lambda _tk, *, no_images=False: ObservationSnapshot(
            state=None,
            text="",
            is_error=True,
            error="camera timeout",
            execution_uncertain=True,
        ),
    )
    try:
        res_err = _make_planner(backend_err).solve(
            system_prompt="Rules.",
            user_message="Go.",
            toolkit=tools_err,
            max_turns=3,
        )
        assert res_err.stop_reason == "execution_state_unknown"
        assert res_err.stop_info["execution_certain"] is False
        assert res_err.error == "camera timeout"
        assert backend_err.requests_seen == []
    finally:
        tools_err.close()

    # 4. Pre-existing toolkit.execution_uncertain halts before collect_observation/submit.
    tools_u = make_policy_tools(unsandboxed_worker / "pre_uncertain")
    backend_u = ScriptedBackend([])
    try:
        tools_u._execution_uncertain = True
        res_u = _make_planner(backend_u).solve(
            system_prompt="Rules.",
            user_message="Go.",
            toolkit=tools_u,
            max_turns=3,
        )
        assert res_u.stop_reason == "execution_state_unknown"
        assert res_u.stop_info["execution_certain"] is False
        assert res_u.stop_info["allow_new_session"] is False
        assert backend_u.requests_seen == []
    finally:
        tools_u.close()


def test_driver_maps_cancelled_overflow_and_error_without_no_code_retry(
    unsandboxed_worker: Path,
) -> None:
    """Regression test (F3): cancelled/overflow/permanent error must not retry as no_code."""
    cases = [
        (BackendResult(error="aborted", is_cancelled=True), "cancelled"),
        (
            BackendResult(error="context length exceeded", is_context_overflow=True),
            "token_window_exceeded",
        ),
        (
            BackendResult(error="401 unauthorized", is_transient=False),
            "planner_error",
        ),
        (
            BackendResult(error="503 service unavailable", is_transient=True),
            "planner_error",
        ),
    ]
    for idx, (result, expected_stop) in enumerate(cases):
        tools = make_policy_tools(unsandboxed_worker / f"f3_case_{idx}")
        backend = ScriptedBackend([result])
        try:
            res = _make_planner(
                backend, max_turn_retries=0, max_no_code_retries=3
            ).solve(
                system_prompt="Rules.",
                user_message="Go.",
                toolkit=tools,
                max_turns=3,
            )
            assert res.stop_reason == expected_stop, (result, res)
            assert len(backend.requests_seen) == 1
        finally:
            tools.close()


def test_input_queue_watcher_interrupt_prefix_token(
    unsandboxed_worker: Path,
) -> None:
    """Regression test (F6): input queue watcher cancels on '/interrupt <msg>'."""
    del unsandboxed_worker
    cancelled = threading.Event()
    in_q: queue.Queue[str | None] = queue.Queue()
    in_q.put("/interrupt stop right now")
    w_stop, w_thread = _start_input_queue_watcher(
        in_q, stop_event=threading.Event(), on_cancel=cancelled.set
    )
    try:
        assert cancelled.wait(timeout=1.0)
    finally:
        _stop_watcher(w_stop, w_thread)
