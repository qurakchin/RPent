# Copyright 2026 The RPent Authors.
# SPDX-License-Identifier: Apache-2.0

"""Persistent Python execution and cancellation across a real child process."""

import asyncio
import json
import socket
import sys
import sysconfig
import threading
import time
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from rpent.cli.policy import planner_policy
from rpent.code_policy import runtime, sandbox
from rpent.code_policy.runtime import CodeSession
from rpent.code_policy.toolkit import CodePolicyTools
from rpent.dashboard.events import NullDashboardEventSink
from rpent.memory import MemoryManager
from rpent.prompt.code_policy import code_policy_api_reference
from rpent.robots.prompt_bundle import PromptBundle
from rpent.session import EnvState, Payload
from rpent.session.env_capture import ToolCallCapture, current_tool_call
from rpent.tools import Toolkit, ToolResult, tool
from rpent.utils import logging as logging_module


class _BlockingToolkit(Toolkit):
    def __init__(self, root: Path) -> None:
        super().__init__(
            dashboard_events=NullDashboardEventSink(),
            state=EnvState(root),
            memory=MemoryManager(root / "memory"),
        )
        self.entered = threading.Event()
        self.release = threading.Event()
        self.stopping = threading.Event()
        self.cancel_count = 0
        self.observations = []
        self.add_tools((self.block, self.move))
        self.add_tool(self.finish, replace=True)

    @tool(readonly=True)
    def block(self) -> ToolResult:
        """Wait for a simulated blocking RPC to return before checking cancellation."""
        self.entered.set()
        if not self.release.wait(5):
            raise RuntimeError("Test did not release the blocking call")
        self.raise_if_cancelled()
        return ToolResult(data={"ok": True})

    @tool
    def move(self, distance: int) -> ToolResult:
        return ToolResult(data={"distance": distance})

    @tool
    def finish(self) -> ToolResult:
        return ToolResult(data={"_finish": True})

    def get_env_state(self, *, command, result, elapsed_s):
        self.observations.append(command)
        return ToolResult(data=result, images=[b"observation"])

    def cancel_active_and_wait(self) -> None:
        self.cancel_count += 1
        self.stopping.set()
        super().cancel_active_and_wait()


@pytest.fixture
def policy(tmp_path, monkeypatch):
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _BlockingToolkit(tmp_path / "robot")
    provider = CodePolicyTools(robot, output_dir=tmp_path)
    try:
        yield provider, robot
    finally:
        robot.release.set()
        provider.close()


def _run(provider, code):
    return provider.execute_tool("python", {"code": code}).data


def test_default_code_prompt_and_dispatch_without_model(tmp_path, monkeypatch):
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = Toolkit(
        dashboard_events=NullDashboardEventSink(),
        state=EnvState(tmp_path / "state"),
        memory=None,
        action_model_available=False,
    )

    @tool(readonly=True)
    def native_status() -> ToolResult:
        return ToolResult(data={"ready": True})

    @tool(name="3d-dock__read-status", readonly=True)
    def dock_status() -> ToolResult:
        return ToolResult(data={"ready": True})

    @tool(readonly=True, requires_action_model=True)
    def use_model() -> ToolResult:
        pytest.fail("A disabled model tool was executed")

    robot.add_tools((native_status, dock_status, use_model))
    args = Namespace(
        policy_mode="code", code_timeout_s=10, code_max_calls=4, no_images=False
    )
    bundle = PromptBundle(
        system=lambda _: "Use direct tools.", user=lambda _: "Observe."
    )
    with planner_policy(robot, args, tmp_path, {"policy_mode": "code"}) as (
        policy,
        variables,
    ):
        prompt = bundle.render("system", variables=variables)
        assert "persistent Python session" in prompt
        assert "robo.native_status" in prompt
        assert "Use direct tools." not in prompt and "robo.use_model" not in prompt
        external_call = "getattr(robo, '3d-dock__read-status')"
        assert f"{external_call}(**arguments)" in prompt
        assert (
            _run(
                policy,
                f'print(robo.native_status()["ready"], {external_call}()["ready"])',
            )["stdout"]
            == "True True\n"
        )
        assert _run(policy, "robo.use_model()")["exception"]["type"] == "AttributeError"
        assert robot.execute_tool("use_model", {}).is_error


def test_variables_survive_python_exceptions(policy):
    provider, robot = policy
    failed = _run(provider, "x = 41\nraise ValueError('retry')")
    assert failed["exception"]["type"] == "ValueError"
    assert not failed["namespace_reset"]
    silent = _run(provider, "x + 1")
    assert silent["exception"] is None
    assert silent["stdout"] == ""
    assert "value" not in silent
    assert _run(provider, "print(x + 1)")["stdout"] == "42\n"
    assert robot.cancel_count == 0


def test_worker_isolates_files_environment_and_network(policy, tmp_path, monkeypatch):
    provider, _ = policy
    marker = tmp_path / "host-only"
    marker.write_text("test", encoding="utf-8")
    marker.chmod(0o600)
    monkeypatch.setenv("RPENT_TEST_HOST_ONLY", "test")
    with socket.create_server(("127.0.0.1", 0)) as listener:
        result = _run(
            provider,
            "import os, socket\n"
            "from pathlib import Path\n"
            "import numpy as np\n"
            "Path('cell-data').write_text('scratch')\n"
            "try:\n"
            f"    Path({str(marker)!r}).read_text()\n"
            "except OSError:\n"
            "    print('files isolated')\n"
            "try:\n"
            f"    Path({str(marker)!r}).chmod(0o644)\n"
            "except OSError:\n"
            "    print('host file permissions isolated')\n"
            "print('RPENT_TEST_HOST_ONLY' in os.environ)\n"
            "try:\n"
            f"    socket.create_connection({listener.getsockname()!r}, timeout=1).close()\n"
            "except OSError:\n"
            "    print('network isolated')\n"
            "try:\n"
            "    socket.socket(socket.AF_UNIX).close()\n"
            "except OSError:\n"
            "    print('unix sockets isolated')\n"
            "try:\n"
            "    child = os.fork()\n"
            "except OSError:\n"
            "    print('process creation blocked')\n"
            "else:\n"
            "    if child == 0:\n"
            "        os._exit(0)\n"
            "    os.waitpid(child, 0)\n"
            "try:\n"
            "    os.kill(os.getppid(), 0)\n"
            "except OSError:\n"
            "    print('host signals blocked')\n"
            "print(robo.move(distance=np.int64(2))['distance'])",
        )
    assert result["exception"] is None
    assert result["stdout"] == (
        "files isolated\nhost file permissions isolated\nFalse\n"
        "network isolated\nunix sockets isolated\n"
        "process creation blocked\nhost signals blocked\n2\n"
    )
    assert marker.stat().st_mode & 0o777 == 0o600
    assert (
        _run(provider, "print(Path('cell-data').read_text())")["stdout"] == "scratch\n"
    )


def test_cell_captures_each_primitive_once_and_returns_latest_feedback(policy):
    provider, robot = policy
    state = robot.state
    state.start_task(instruction="Move twice.", config=Payload("test", {}))
    cell_id = state.register_tool_call(
        planner_id=None, name="python", arguments=Payload("test", {})
    )
    with ToolCallCapture(state, cell_id).bind():
        result = provider.execute_tool(
            "python", {"code": "robo.move(distance=1)\nprint(robo.move(distance=2))"}
        )
    assert result.data["exception"] is None
    assert result.data["primitive_call_count"] == 2
    assert result.data["last_tool_result"] == {"distance": 2}
    assert "'distance': 2" in result.data["stdout"]
    assert result.images == [b"observation"]
    assert robot.observations == [
        {"action": "move", "distance": 1},
        {"action": "move", "distance": 2},
    ]
    assert provider.state is robot.state
    assert {item.name for item in provider.list_tools()} == {"python"}
    assert provider.execute_tool("move", {"distance": 3}).is_error
    cell, first, second = state.tool_call_records()
    assert (
        cell.name == "python"
        and cell.raw_result.data["data"]["primitive_call_count"] == 2
    )
    assert [call.feedback.data for call in (first, second)] == [
        {"distance": 1},
        {"distance": 2},
    ]
    for call in (first, second):
        assert call.origin == "program" and call.status == "completed"
        assert call.source_ids["rpent.parent_tool_call_id"] == cell_id


def test_nested_call_cancelled_before_admission_has_no_execution_times(policy):
    provider, robot = policy
    state = robot.state
    state.start_task(instruction="Move.", config=Payload("test", {}))
    cell_id = state.register_tool_call(
        planner_id=None, name="python", arguments=Payload("test", {})
    )
    robot.cancel_active_and_wait()
    with ToolCallCapture(state, cell_id).bind():
        _run(provider, "robo.move(distance=1)")
    _, child = state.tool_call_records()
    assert child.status == "not_executed"
    assert child.started_at is None and child.ended_at is None
    assert child.feedback.data["code"] == "tool_cancelled"
    assert robot.observations == []


@pytest.mark.parametrize("code", ["while True: pass", "import os; os._exit(2)"])
def test_worker_failure_or_timeout_allows_a_fresh_cell(policy, code):
    provider, robot = policy
    provider._timeout_s = 0.5
    result = _run(provider, "x = 41\n" + code)
    assert result["interrupted"] and result["namespace_reset"]
    assert result["timed_out"] is code.startswith("while")
    assert robot.cancel_count == 1
    assert _run(provider, "print('x' in globals())")["stdout"] == "False\n"
    assert _run(provider, "print(6 * 7)")["stdout"] == "42\n"


@pytest.mark.parametrize("external", [False, True])
def test_cancellation_drains_robot_and_external_stop_requires_resume(policy, external):
    provider, robot = policy
    provider._timeout_s = 5 if external else 0.5
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(_run, provider, "x = 41\nrobo.block()")
        stop = None
        try:
            assert robot.entered.wait(3)
            if external:
                stop = pool.submit(provider.cancel_active_and_wait)
            assert robot.stopping.wait(3)
            assert not running.done()
            if stop is not None:
                assert not stop.done()
        finally:
            robot.release.set()
        result = running.result(timeout=3)
        if stop is not None:
            stop.result(timeout=3)
    assert result["namespace_reset"]
    assert result["timed_out"] is not external
    if external:
        provider.cancel_active_and_wait()
        assert _run(provider, "42")["code"] == "tool_cancelled"
        provider.resume_calls()
    assert robot.cancel_count == 1
    assert _run(provider, "print('x' in globals())")["stdout"] == "False\n"
    if external:
        provider.cancel_active_and_wait()
        assert robot.cancel_count == 2


def test_worker_starts_with_symlinked_library_paths(tmp_path, monkeypatch):
    paths = {
        "stdlib": Path(sysconfig.get_path("stdlib")),
        "platstdlib": Path(
            sysconfig.get_path("platstdlib", vars={"platbase": sys.base_exec_prefix})
        ),
    }
    aliases = {}
    for name, root in paths.items():
        alias = tmp_path / name
        alias.symlink_to(root.parent, target_is_directory=True)
        aliases[name] = str(alias / root.name)
    monkeypatch.setattr(
        sandbox,
        "sysconfig",
        SimpleNamespace(
            get_path=lambda name, **kwargs: aliases[name],
            get_config_var=sysconfig.get_config_var,
        ),
    )
    session = CodeSession(tools=[], dispatch=lambda *_: {}, workspace=tmp_path)
    try:
        result = session.execute("print(42)", timeout_s=5)
    finally:
        session.close()

    assert result["exception"] is None
    assert result["stdout"] == "42\n"


def test_startup_failure_reports_current_worker_stderr(tmp_path, monkeypatch):
    log_path = tmp_path / "worker.stderr.log"
    log_path.write_text("Previous worker diagnostic\n", encoding="utf-8")
    monkeypatch.setattr(
        runtime,
        "worker_command",
        lambda scratch: (
            [sys.executable, "-c", "import sys; sys.exit('Current worker diagnostic')"],
            {},
        ),
    )
    session = CodeSession(tools=[], dispatch=lambda *_: {}, workspace=tmp_path)
    try:
        result = session.execute("print(42)", timeout_s=3)
    finally:
        session.close()

    message = result["exception"]["message"]
    assert "worker.stderr.log" in message
    assert "Current worker diagnostic" in message
    assert "Previous worker diagnostic" not in message
    assert result["namespace_reset"] is True


def test_cancel_at_cell_completion_keeps_session_stopped(tmp_path, monkeypatch):
    session = CodeSession(tools=[], dispatch=lambda *_: {}, workspace=tmp_path)
    reached = threading.Event()
    release = threading.Event()
    calls = 0

    def pause_at_elapsed_time():
        nonlocal calls
        calls += 1
        if calls == 2:
            reached.set()
            assert release.wait(3)
        return time.monotonic()

    monkeypatch.setattr(
        runtime, "time", SimpleNamespace(monotonic=pause_at_elapsed_time)
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(session.execute, "x = 41", timeout_s=5)
            try:
                assert reached.wait(3)
                session.cancel()
            finally:
                release.set()
            running.result(timeout=3)
        with pytest.raises(RuntimeError, match="resume it first"):
            session.execute("print(1)", timeout_s=3)
        session.resume()
        assert (
            session.execute("print('x' in globals())", timeout_s=3)["stdout"]
            == "False\n"
        )
    finally:
        session.close()


def test_timeout_discards_already_queued_cells(policy):
    provider, robot = policy
    provider._timeout_s = 0.5
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(_run, provider, "robo.block()")
        try:
            assert robot.entered.wait(3)
            waiting = pool.submit(_run, provider, "stale = True")
            with provider._scheduler.condition:
                assert provider._scheduler.condition.wait_for(
                    lambda: len(provider._scheduler.pending) == 1, timeout=3
                )
            assert robot.stopping.wait(3)
        finally:
            robot.release.set()
        assert running.result(timeout=3)["timed_out"]
        assert waiting.result(timeout=3)["code"] == "tool_cancelled"
    assert _run(provider, "print('stale' in globals())")["stdout"] == "False\n"


@pytest.mark.parametrize("include_images", [False, True])
def test_python_returns_finish_without_closing_borrowed_robot(policy, include_images):
    provider, robot = policy
    provider._include_images = include_images
    state = robot.state
    state.start_task(instruction="Finish once.", config=Payload("test", {}))
    assert _run(provider, "x = 1")["exception"] is None
    provider._timeout_s = 1
    code = (
        "print('before finish')\n"
        "try:\n"
        "    robo.finish()\n"
        "finally:\n"
        "    while True:\n"
        "        pass\n"
    )
    result = provider.execute_tool("python", {"code": code})
    assert result.data == {"_finish": True}
    assert result.images == ([b"observation"] if include_images else [])
    assert robot.observations == [{"action": "finish"}]
    # The finish cell keeps its full output in the session record track.
    cell = state.code_cell_records()[-1]
    assert cell.status == "completed"
    assert cell.outcome.data["finished"] is True
    assert cell.outcome.data["timed_out"] is False
    assert cell.outcome.data["stdout"] == "before finish\n"
    assert _run(provider, "x = 2")["code"] == "tool_cancelled"
    provider.close()
    assert not robot.execute_tool("move", {"distance": 1}).is_error


@pytest.mark.parametrize("name", ["request_scene_reset", "request_operator_verdict"])
def test_operator_requests_are_only_available_as_top_level_tools(
    tmp_path, monkeypatch, name
):
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _BlockingToolkit(tmp_path / "robot")
    requests = []

    @tool(name=name, readonly=True)
    def request(message: str) -> ToolResult:
        requests.append(message)
        return ToolResult(data={"status": "confirmed"})

    robot.add_tool(request)
    provider = CodePolicyTools(robot, output_dir=tmp_path)
    try:
        assert {item.name for item in provider.list_tools()} == {"python", name}
        assert f"robo.{name}" not in code_policy_api_reference(provider.robot_tools())
        result = _run(provider, f"robo.{name}(message='inside Python')")
        assert result["exception"]["type"] == "AttributeError"
        top_level = provider.execute_tool(name, {"message": "top level"})
        assert top_level.data == {"status": "confirmed"}
        assert requests == ["top level"]
    finally:
        provider.close()
        robot.close()


@pytest.mark.parametrize("name", ["request_scene_reset", "request_operator_verdict"])
def test_operator_requests_do_not_double_capture_with_trajectory_recording(
    tmp_path, monkeypatch, name
):
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _BlockingToolkit(tmp_path / "robot")

    @tool(name=name, readonly=True)
    def request(message: str) -> ToolResult:
        return ToolResult(data={"status": "confirmed"}, images=[b"img"])

    robot.add_tool(request)
    provider = CodePolicyTools(robot, output_dir=tmp_path, include_images=False)
    try:
        state = robot.state
        state.start_task(
            instruction="Verify operator capture.", config=Payload("test", {})
        )
        call_id = state.register_tool_call(
            planner_id=None,
            name=name,
            arguments=Payload("test", {"message": "top level"}),
        )
        provider.set_tool_budget(1)
        with ToolCallCapture(state, call_id).bind():
            result = provider.execute_tool(name, {"message": "top level"})
        assert result.data == {"status": "confirmed"}
        assert result.images == []
        records = state.tool_call_records()
        assert len(records) == 1
        assert records[0].status == "completed"
        assert records[0].raw_result.data == {
            "data": {"status": "confirmed"},
            "images": [b"img"],
        }
        assert provider.tool_calls_used == 1

        bad_args = provider.execute_tool(name, {})
        assert bad_args.is_error
        assert provider.tool_calls_used == 1

        limited = provider.execute_tool(name, {"message": "over budget"})
        assert limited.data["code"] == "tool_limit"

        provider.set_tool_budget(None)
        provider.cancel_active_and_wait()
        cancelled = provider.execute_tool(name, {"message": "while paused"})
        assert cancelled.data["code"] == "tool_cancelled"
        assert cancelled.data["interrupted"] is True
    finally:
        provider.close()
        robot.close()


@pytest.mark.parametrize("fail_drain", [False, True])
def test_concurrent_cancels_wait_on_same_drain_and_report_error(
    tmp_path, monkeypatch, fail_drain
):
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _BlockingToolkit(tmp_path / "robot")
    if fail_drain:
        orig_cancel = robot.cancel_active_and_wait

        def failing_cancel():
            orig_cancel()
            raise RuntimeError("robot stop failed")

        robot.cancel_active_and_wait = failing_cancel
    provider = CodePolicyTools(robot, output_dir=tmp_path)
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            op = pool.submit(robot.execute_tool, "block", {})
            try:
                assert robot.entered.wait(3)
                cancel1 = pool.submit(provider.cancel_active_and_wait)
                assert robot.stopping.wait(3)
                cancel2 = pool.submit(provider.cancel_active_and_wait)
                time.sleep(0.05)
                assert not cancel1.done()
                assert not cancel2.done()
                assert robot.cancel_count == 1
            finally:
                robot.release.set()
            op.result(timeout=3)
            if fail_drain:
                with pytest.raises(
                    RuntimeError, match="Code-policy robot cancellation failed"
                ) as exc1:
                    cancel1.result(timeout=3)
                with pytest.raises(
                    RuntimeError, match="Code-policy robot cancellation failed"
                ) as exc2:
                    cancel2.result(timeout=3)
                assert isinstance(exc1.value.__cause__, RuntimeError)
                assert "robot stop failed" in str(exc1.value.__cause__)
                assert isinstance(exc2.value.__cause__, RuntimeError)
                assert "robot stop failed" in str(exc2.value.__cause__)
            else:
                cancel1.result(timeout=3)
                cancel2.result(timeout=3)
            assert robot.cancel_count == 1
    finally:
        try:
            if fail_drain:
                with pytest.raises(
                    RuntimeError, match="Code-policy robot cancellation failed"
                ):
                    provider.close()
            else:
                provider.close()
        finally:
            if fail_drain:
                robot.cancel_active_and_wait = orig_cancel
            robot.close()


def test_code_session_concurrent_cancels_wait_and_propagate_drain_error(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def on_interrupt() -> None:
        nonlocal calls
        calls += 1
        entered.set()
        assert release.wait(3)
        raise RuntimeError("drain boom")

    session = CodeSession(
        tools=[], dispatch=lambda *_: {}, workspace=tmp_path, on_interrupt=on_interrupt
    )
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            c1 = pool.submit(session.cancel)
            assert entered.wait(3)
            c2 = pool.submit(session.cancel)
            time.sleep(0.05)
            assert not c1.done()
            assert not c2.done()
            release.set()
            with pytest.raises(RuntimeError, match="drain boom"):
                c1.result(timeout=3)
            with pytest.raises(RuntimeError, match="drain boom"):
                c2.result(timeout=3)
        assert calls == 1
    finally:
        release.set()
        with pytest.raises(RuntimeError, match="drain boom"):
            session.close()
        assert session._state.value == "closed"


def test_timeout_during_finish_keeps_cell_record_and_planner_result_consistent(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _BlockingToolkit(tmp_path / "robot")
    finish_entered = threading.Event()
    finish_release = threading.Event()

    @tool(name="finish")
    def slow_finish() -> ToolResult:
        finish_entered.set()
        if not finish_release.wait(5):
            raise RuntimeError("Test did not release finish")
        return ToolResult(data={"_finish": True})

    robot.add_tool(slow_finish, replace=True)
    provider = CodePolicyTools(robot, output_dir=tmp_path, timeout_s=0.2)
    state = robot.state
    state.start_task(instruction="Finish slowly.", config=Payload("test", {}))
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(
                provider.execute_tool, "python", {"code": "robo.finish()"}
            )
            try:
                assert finish_entered.wait(3)
                assert robot.stopping.wait(3)
            finally:
                finish_release.set()
            result = running.result(timeout=3)

        assert "_finish" not in result.data
        assert result.data["interrupted"] is True
        assert result.data["timed_out"] is True
        assert result.data["namespace_reset"] is True
        assert result.data["finished"] is False
        assert result.data["exception"]["type"] == "TimeoutError"

        cell = state.code_cell_records()[-1]
        assert cell.status == "timed_out"
        assert cell.outcome.data["finished"] is False
        assert cell.outcome.data["interrupted"] is True
        assert cell.outcome.data["timed_out"] is True
        assert cell.outcome.data["exception"]["type"] == "TimeoutError"

        follow_up = provider.execute_tool("python", {"code": "print(42)"})
        assert follow_up.data["stdout"] == "42\n"
        assert follow_up.data["finished"] is False
        assert "_finish" not in follow_up.data
    finally:
        finish_release.set()
        provider.close()
        robot.close()


def test_resume_during_active_drain_keeps_inner_toolkit_paused(tmp_path, monkeypatch):
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _BlockingToolkit(tmp_path / "robot")
    provider = CodePolicyTools(robot, output_dir=tmp_path)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            op = pool.submit(robot.execute_tool, "block", {})
            try:
                assert robot.entered.wait(3)
                cancel = pool.submit(provider.cancel_active_and_wait)
                assert robot.stopping.wait(3)
                with pytest.raises(RuntimeError, match="Cannot resume"):
                    provider.resume_calls()
                assert (
                    robot.execute_tool("move", {"distance": 1}).data["code"]
                    == "tool_cancelled"
                )
            finally:
                robot.release.set()
            cancel.result(timeout=3)
            op.result(timeout=3)
        provider.resume_calls()
        assert robot.execute_tool("move", {"distance": 1}).data == {"distance": 1}
    finally:
        provider.close()
        robot.close()


def test_code_cell_records_roundtrip_and_empty_gate(tmp_path):
    state = EnvState(tmp_path / "state")
    state.start_task(instruction="Cells.", config=Payload("test", {}))
    call_id = state.register_tool_call(
        planner_id=None, name="move", arguments=Payload("test", {})
    )
    now = datetime.now(timezone.utc)
    cell_id = state.register_code_cell(
        cell=1,
        tool_call_id=None,
        child_tool_call_ids=[call_id],
        status="completed",
        source=Payload(
            "rpent.code_cell_source",
            {"code": "robo.move(distance=1)"},
            completeness="complete",
        ),
        outcome=Payload(
            "rpent.code_cell_result", {"stdout": ""}, completeness="complete"
        ),
        started_at=now,
        ended_at=now,
    )
    assert cell_id == "C1"
    state.end_task(status="completed", stop_reason="test")
    root = state.save_planner_trajectory()
    lines = (root / "code_cells.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    saved = json.loads(lines[0])
    assert saved["cell_id"] == "C1"
    assert saved["status"] == "completed"
    assert saved["source"]["data"]["code"] == "robo.move(distance=1)"
    assert saved["child_tool_call_ids"] == [call_id]

    empty = EnvState(tmp_path / "empty")
    empty.start_task(instruction="No cells.", config=Payload("test", {}))
    empty.end_task(status="completed", stop_reason="test")
    empty_root = empty.save_planner_trajectory()
    assert not (empty_root / "code_cells.jsonl").exists()


def test_parentless_python_call_records_unlinked_children(policy):
    provider, robot = policy
    state = robot.state
    state.start_task(instruction="Move once.", config=Payload("test", {}))
    result = _run(provider, "print(robo.move(distance=1))")
    assert result["exception"] is None
    cells = state.code_cell_records()
    assert len(cells) == 1
    assert cells[0].tool_call_id is None
    assert cells[0].status == "completed"
    children = state.tool_call_records()
    assert children[0].planner_id is None
    assert [call.tool_call_id for call in children] == cells[0].child_tool_call_ids


def test_python_without_task_records_nothing_and_writes_no_private_track(
    policy, tmp_path
):
    provider, robot = policy
    result = _run(provider, "robo.move(distance=1)")
    assert result["exception"] is None
    assert robot.state.code_cell_records() == []
    assert robot.state.tool_call_records() == []
    code_dir = tmp_path / "code_policy"
    assert not list(code_dir.glob("cell_*.json"))
    assert not (code_dir / "calls.jsonl").exists()
    # The cell source stays a sandbox runtime file under scratch/.
    assert (code_dir / "scratch" / "cell_000001.py").exists()


@pytest.mark.parametrize(
    ("code", "status"),
    [("while True: pass", "timed_out"), ("import os; os._exit(2)", "failed")],
)
def test_cell_status_derivation_covers_interrupted_outcomes(policy, code, status):
    provider, _ = policy
    provider._timeout_s = 0.5
    provider.state.start_task(instruction="Interrupt.", config=Payload("test", {}))
    _run(provider, code)
    cell = provider.state.code_cell_records()[-1]
    assert cell.status == status


def test_robot_side_interrupt_marks_cell_cancelled_and_stop_external(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _BlockingToolkit(tmp_path / "robot")

    @tool
    def halt() -> ToolResult:
        return ToolResult(data={"interrupted": True})

    robot.add_tool(halt)
    provider = CodePolicyTools(robot, output_dir=tmp_path)
    try:
        provider.state.start_task(instruction="Halt.", config=Payload("test", {}))
        result = _run(provider, "robo.halt()")
        assert result["interrupted"] is True
        assert provider._stop == "external"
        cell = provider.state.code_cell_records()[-1]
        assert cell.status == "cancelled"
    finally:
        provider.close()
        robot.close()


def test_internal_stop_yields_to_external_stop_without_auto_resume(policy):
    provider, _ = policy
    provider._stop_robot()
    assert provider._stop == "internal"
    provider._resume(external=False)
    assert provider._stop is None
    provider.cancel_active_and_wait()
    assert provider._stop == "external"
    provider._resume(external=False)
    assert provider._stop == "external"
    provider.resume_calls()
    assert provider._stop is None


def test_python_result_payload_keys_are_frozen(policy):
    provider, _ = policy
    result = _run(provider, "print('x')")
    assert set(result) == {
        "stdout",
        "stderr",
        "exception",
        "interrupted",
        "timed_out",
        "namespace_reset",
        "cell",
        "source_file",
        "elapsed_s",
        "primitive_call_count",
        "last_tool_result",
        "finished",
    }


def test_capture_context_propagates_through_to_thread(tmp_path):
    state = EnvState(tmp_path / "state")
    state.start_task(instruction="Bind.", config=Payload("test", {}))
    call_id = state.register_tool_call(
        planner_id=None, name="move", arguments=Payload("test", {})
    )

    async def scenario():
        with ToolCallCapture(state, call_id).bind():
            return await asyncio.to_thread(current_tool_call.get)

    assert asyncio.run(scenario()).tool_call_id == call_id
