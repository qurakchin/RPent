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

"""Unit tests for StatelessCodePolicyTools and CodeSession.namespace_epoch."""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from rpent.code_policy import runtime
from rpent.code_policy.runtime import CodeSession
from rpent.code_policy.toolkit import CodePolicyCallLimitError
from rpent.dashboard.events import NullDashboardEventSink
from rpent.planner.stateless.history import CellRecord
from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools
from rpent.session import EnvState
from rpent.tools import Toolkit, ToolResult, tool
from rpent.utils import logging as logging_module

_MINI_WORKER_SCRIPT = textwrap.dedent(
    """
    import contextlib
    import io
    import json
    import sys

    sys.stdout.write(json.dumps({"kind": "ready"}) + "\\n")
    sys.stdout.flush()

    namespace = {}
    for raw in sys.stdin:
        msg = json.loads(raw)
        if msg.get("kind") != "execute":
            continue
        out = io.StringIO()
        err = io.StringIO()
        exc_info = None
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                exec(compile(msg["code"], msg["filename"], "exec"), namespace)
        except Exception as exc:
            exc_info = {
                "type": type(exc).__name__,
                "message": str(exc),
                "traceback": "",
            }
        reply = {
            "kind": "result",
            "result": {
                "stdout": out.getvalue(),
                "stderr": err.getvalue(),
                "exception": exc_info,
            },
        }
        sys.stdout.write(json.dumps(reply) + "\\n")
        sys.stdout.flush()
    """
).strip()


class _DemoToolkit(Toolkit):
    def __init__(self, root: Path) -> None:
        super().__init__(
            dashboard_events=NullDashboardEventSink(),
            state=EnvState(root),
            memory=None,
        )
        self.add_tools((self.sense, self.move, self.secret_tool))
        self.add_tool(self.finish, replace=True)

    @tool(readonly=True)
    def sense(self) -> ToolResult:
        return ToolResult(data={"ok": True})

    @tool
    def move(self, dx: float) -> ToolResult:
        return ToolResult(data={"dx": dx})

    @tool(readonly=True)
    def secret_tool(self) -> ToolResult:
        return ToolResult(data={"secret": 1})

    @tool
    def finish(self, success: bool = True) -> ToolResult:
        return ToolResult(data={"_finish": True, "success": success})


def _make_fake_session_execute(
    policy: StatelessCodePolicyTools,
    responses: list[dict[str, Any]],
    *,
    finish_on_calls: set[int] | None = None,
) -> list[str]:
    seen_codes: list[str] = []
    finish_indices = finish_on_calls or set()

    def _fake_execute(code: str, *, timeout_s: float) -> dict[str, Any]:
        del timeout_s
        idx = len(seen_codes)
        seen_codes.append(code)
        payload = dict(responses[idx])
        payload.setdefault("cell", idx + 1)
        payload.setdefault("namespace_epoch", 0)
        payload.setdefault("stdout", "")
        payload.setdefault("stderr", "")
        payload.setdefault("exception", None)
        payload.setdefault("interrupted", False)
        payload.setdefault("timed_out", False)
        payload.setdefault("namespace_reset", False)
        if idx in finish_indices:
            policy._finish_result = {"_finish": True, "success": True}
        return payload

    policy._session.execute = _fake_execute  # type: ignore[method-assign]
    return seen_codes


def test_one_cell_per_turn_gate_and_begin_turn_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _DemoToolkit(tmp_path / "robot")
    policy = StatelessCodePolicyTools(robot, output_dir=tmp_path, max_calls=10)
    try:
        seen = _make_fake_session_execute(
            policy,
            [
                {"cell": 1, "stdout": "turn0\n", "namespace_epoch": 0},
                {"cell": 2, "stdout": "turn1\n", "namespace_epoch": 0},
            ],
        )

        policy.begin_turn(0)
        first = policy.execute_tool("python", {"code": "print('turn0')"})
        assert first.data["stdout"] == "turn0\n"
        assert policy.cells_in_turn == 1
        assert len(seen) == 1

        # Second execute_tool call returns code="cell_limit" cleanly without running.
        blocked = policy.execute_tool("python", {"code": "print('extra')"})
        assert blocked.data["code"] == "cell_limit"
        assert "one python cell" in blocked.data["error"].lower()
        assert len(seen) == 1

        # Direct python() call raises CodePolicyCallLimitError.
        with pytest.raises(CodePolicyCallLimitError, match="one python cell"):
            policy.python("print('direct extra')")
        assert len(seen) == 1

        # begin_turn resets the gate for the next turn.
        policy.begin_turn(1)
        assert policy.turn == 1
        assert policy.cells_in_turn == 0
        assert policy.last_cell_record is None

        second = policy.execute_tool("python", {"code": "print('turn1')"})
        assert second.data["stdout"] == "turn1\n"
        assert policy.cells_in_turn == 1
        assert len(seen) == 2
    finally:
        policy.close()


def test_cell_callback_receives_accurate_cell_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _DemoToolkit(tmp_path / "robot")
    received_init: list[CellRecord] = []
    received_replaced: list[CellRecord] = []

    policy = StatelessCodePolicyTools(
        robot,
        output_dir=tmp_path,
        on_cell_record=received_init.append,
    )
    try:

        def _fake_execute(code: str, *, timeout_s: float) -> dict[str, Any]:
            del code, timeout_s
            policy._calls = 3
            policy._last_result = {"ok": True}
            return {
                "cell": 7,
                "namespace_epoch": 2,
                "stdout": "hello\n",
                "stderr": "warn\n",
                "exception": {
                    "type": "RuntimeError",
                    "message": "boom",
                    "traceback": "tb line",
                },
                "interrupted": False,
                "timed_out": False,
                "namespace_reset": False,
            }

        policy._session.execute = _fake_execute  # type: ignore[method-assign]

        policy.begin_turn(4)
        policy.execute_tool("python", {"code": "x = 1"})

        assert len(received_init) == 1
        rec = received_init[0]
        assert rec.turn == 4
        assert rec.cell == 7
        assert rec.namespace_epoch == 2
        assert rec.stdout == "hello\n"
        assert rec.stderr == "warn\n"
        assert rec.error == "RuntimeError: boom\ntb line"
        assert rec.primitive_call_count == 3
        assert rec.finished is False
        assert rec.last_tool_result == {"ok": True}
        assert policy.last_cell_record == rec

        policy.set_cell_callback(received_replaced.append)
        policy.begin_turn(5)
        policy.execute_tool("python", {"code": "x = 2"})
        assert len(received_init) == 1
        assert len(received_replaced) == 1
        assert received_replaced[0].turn == 5
    finally:
        policy.close()


def test_terminal_finish_result_latches_across_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _DemoToolkit(tmp_path / "robot")
    records: list[CellRecord] = []
    policy = StatelessCodePolicyTools(
        robot,
        output_dir=tmp_path,
        on_cell_record=records.append,
    )
    try:
        seen = _make_fake_session_execute(
            policy,
            [{"cell": 1, "stdout": "done\n", "namespace_epoch": 0}],
            finish_on_calls={0},
        )

        policy.begin_turn(0)
        res = policy.execute_tool("python", {"code": "robo.finish(success=True)"})
        assert res.data == {"_finish": True, "success": True}
        assert policy.finish_result == {"_finish": True, "success": True}
        assert records[0].finished is True

        # Even after begin_turn, latched finish rejects further cells.
        policy.begin_turn(1)
        rejected = policy.execute_tool("python", {"code": "print('after finish')"})
        assert rejected.data["code"] == "cell_limit"
        assert "already finished" in rejected.data["error"].lower()
        assert len(seen) == 1

        with pytest.raises(CodePolicyCallLimitError, match="already finished"):
            policy.python("print('direct after finish')")
        assert len(seen) == 1
    finally:
        policy.close()


def test_resume_calls_gives_up_at_its_timeout_without_resuming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bounded drain that cannot finish leaves the external stop in place."""

    class _InterruptedRobot(_DemoToolkit):
        @tool(readonly=True)
        def sense(self) -> ToolResult:
            return ToolResult(data={"interrupted": True})

    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _InterruptedRobot(tmp_path / "robot")
    policy = StatelessCodePolicyTools(robot, output_dir=tmp_path)
    resumes: list[str] = []
    try:
        monkeypatch.setattr(policy._session, "cancel", lambda: None)
        monkeypatch.setattr(
            policy._session, "resume", lambda: resumes.append("resumed")
        )

        policy._dispatch("sense", {})
        assert policy._stop == "external"

        with policy.tool_operation(readonly=True):
            with pytest.raises(TimeoutError, match="still active or pending"):
                policy.resume_calls(timeout_s=0.1)
            # The bound only ends the wait: the stop is still pending and
            # nothing resumed behind the caller's back.
            assert resumes == []
            assert policy._stop == "external"

        policy.resume_calls()
        assert resumes == ["resumed"]
        assert policy._stop is None
    finally:
        policy.close()


def test_exclude_tools_removes_tools_from_declarations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _DemoToolkit(tmp_path / "robot")
    policy = StatelessCodePolicyTools(
        robot,
        output_dir=tmp_path,
        exclude_tools=("secret_tool", "move"),
    )
    try:
        names = {decl.name for decl in policy.robot_tools()}
        assert "sense" in names
        assert "finish" in names
        assert "secret_tool" not in names
        assert "move" not in names
    finally:
        policy.close()


def test_code_session_namespace_epoch_increments_on_worker_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_file = tmp_path / "mini_worker.py"
    worker_file.write_text(_MINI_WORKER_SCRIPT, encoding="utf-8")

    monkeypatch.setattr(
        runtime,
        "worker_command",
        lambda scratch: ([sys.executable, "-u", str(worker_file)], {}),
    )

    session = CodeSession(tools=[], dispatch=lambda *_: {}, workspace=tmp_path)
    try:
        assert session.namespace_epoch == 0

        r1 = session.execute("x = 41\nprint(x)", timeout_s=5)
        assert r1["exception"] is None
        assert r1["stdout"] == "41\n"
        assert r1["namespace_epoch"] == 0
        assert session.namespace_epoch == 0

        # Same worker preserves namespace and epoch.
        r2 = session.execute("print(x + 1)", timeout_s=5)
        assert r2["exception"] is None
        assert r2["stdout"] == "42\n"
        assert r2["namespace_epoch"] == 0
        assert session.namespace_epoch == 0

        # Timeout interrupts worker and marks namespace_reset.
        r3 = session.execute("import time\ntime.sleep(5)", timeout_s=0.15)
        assert r3["interrupted"] is True
        assert r3["timed_out"] is True
        assert r3["namespace_reset"] is True
        assert r3["namespace_epoch"] == 0

        # Resuming and running a new cell spawns a fresh worker and increments epoch.
        session.resume()
        r4 = session.execute("print('x' in globals())", timeout_s=5)
        assert r4["exception"] is None
        assert r4["stdout"] == "False\n"
        assert r4["namespace_epoch"] == 1
        assert session.namespace_epoch == 1

        # Explicit cancel + resume increments epoch again.
        session.cancel()
        session.resume()
        r5 = session.execute("print('restarted')", timeout_s=5)
        assert r5["exception"] is None
        assert r5["stdout"] == "restarted\n"
        assert r5["namespace_epoch"] == 2
        assert session.namespace_epoch == 2
    finally:
        session.close()
