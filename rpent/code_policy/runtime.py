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

"""Persistent Python workers with strict protocol messages and host dispatch."""

from __future__ import annotations

import enum
import math
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rpent.code_policy.protocol import (
    ExecuteRequest,
    HostCall,
    OutputSnapshot,
    ProtocolError,
    encode_execute,
    encode_return_data,
    encode_return_error,
    parse_call,
    parse_ready,
    parse_worker_result,
    read_message,
)
from rpent.code_policy.sandbox import worker_command
from rpent.tools.toolkit import DEFAULT_DRAIN_TIMEOUT_S
from rpent.utils.logging import get_logger

logger = get_logger("code_policy.runtime")

MAX_SOURCE_BYTES = 64 * 1024
MAX_STARTUP_DIAGNOSTIC_BYTES = 4096


class CellAbort(RuntimeError):
    """Fatal host-side dispatch error that aborts the active Python cell."""


class CellBudgetExceeded(CellAbort):
    """The cell exhausted its protocol call budget."""


class CodeSessionTimeout(TimeoutError):
    """Timed out waiting for code-session cleanup."""


class _State(enum.Enum):
    IDLE = "idle"
    RUNNING = "running"
    # Interrupted while a cell runs; becomes STOPPED once ``execute`` drains it.
    STOPPING = "stopping"
    # Interrupted and drained; ``resume`` starts a fresh namespace.
    STOPPED = "stopped"
    CLOSED = "closed"


class _InterruptKind(enum.Enum):
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    FAILURE = "failure"


@dataclass(frozen=True, slots=True)
class _Interruption:
    reason: str
    kind: _InterruptKind


@dataclass(frozen=True, slots=True)
class CellResult:
    """Outcome of one Python cell."""

    stdout: str
    stderr: str
    exception: dict[str, str] | None
    interrupted: bool
    timed_out: bool
    namespace_reset: bool
    cell: int
    source_file: str
    elapsed_s: float

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-serializable cell result payload."""
        return {
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exception": self.exception,
            "interrupted": self.interrupted,
            "timed_out": self.timed_out,
            "namespace_reset": self.namespace_reset,
            "cell": self.cell,
            "source_file": self.source_file,
            "elapsed_s": self.elapsed_s,
        }


class _SessionInterrupted(Exception):
    """Internal signal that cancellation or timeout stopped the cell loop."""


def _validate_drain_timeout(value: float) -> float:
    if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError("drain_timeout_s must be positive and finite")
    return float(value)


class CodeSession:
    """Own a Python namespace in a separate, cancellable process.

    Dispatch runs synchronously in ``execute``'s caller. Every interruption kills
    Python and calls ``on_interrupt`` once outside the session lock; the callback
    may wait for host operations to drain. Drain waits are bounded and raise
    :class:`CodeSessionTimeout`. ``execute`` returns only after the in-flight
    dispatch finishes; killing Python does not stop a physical robot.
    Dispatch returns None to end the cell after a finish verdict.
    """

    def __init__(
        self,
        *,
        tools: list[str],
        dispatch: Callable[[str, dict[str, Any]], dict[str, Any] | None],
        workspace: Path,
        on_interrupt: Callable[[], None] | None = None,
        drain_timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S,
    ) -> None:
        self._tools = frozenset(tools)
        self._dispatch = dispatch
        self._workspace = Path(workspace).resolve()
        self._on_interrupt = on_interrupt
        self._drain_timeout_s = _validate_drain_timeout(drain_timeout_s)
        self._condition = threading.Condition()
        self._state = _State.IDLE
        self._process: subprocess.Popen[bytes] | None = None
        self._interruption: _Interruption | None = None
        self._cell = 0
        self._draining = False
        self._drain_thread: int | None = None
        self._drain_error: BaseException | None = None

    @property
    def cell(self) -> int:
        """Return the current cell number used by source and result artifacts."""
        with self._condition:
            return self._cell

    @property
    def state(self) -> str:
        """Return the lifecycle state name."""
        with self._condition:
            return self._state.value

    def _start(self, diagnostics_path: Path) -> tuple[subprocess.Popen[bytes], int]:
        # Called under the state lock so cancel cannot miss a newly started worker.
        scratch = self._workspace / "scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        command, environment = worker_command(scratch)
        with diagnostics_path.open("ab") as diagnostics:
            offset = diagnostics.tell()
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=diagnostics,
                cwd=scratch,
                env=environment,
            )
        self._process = process
        return process, offset

    def _interrupt(
        self,
        reason: str,
        *,
        kind: _InterruptKind,
        cell: int | None = None,
        raise_error: bool = False,
    ) -> None:
        with self._condition:
            if kind is _InterruptKind.TIMEOUT and (
                self._state is not _State.RUNNING or cell != self._cell
            ):
                return
            if self._state is _State.RUNNING:
                self._state = _State.STOPPING
            elif self._state is _State.IDLE:
                self._state = _State.STOPPED
            else:
                if (
                    kind is not _InterruptKind.TIMEOUT
                    and self._drain_thread != threading.get_ident()
                ):
                    drained = self._condition.wait_for(
                        lambda: not self._draining,
                        timeout=self._drain_timeout_s,
                    )
                    if not drained:
                        raise CodeSessionTimeout(
                            "Timed out waiting for code session cleanup"
                        )
                    if raise_error and self._drain_error is not None:
                        raise self._drain_error
                return
            self._interruption = _Interruption(reason=reason, kind=kind)
            if self._process is not None and self._process.poll() is None:
                self._process.kill()
            if self._on_interrupt is None:
                return
            self._draining = True
            self._drain_thread = threading.get_ident()
            self._drain_error = None
        error: BaseException | None = None
        try:
            self._on_interrupt()
        except BaseException as exc:
            error = exc
            if raise_error:
                raise
        finally:
            with self._condition:
                self._drain_error = error
                self._draining = False
                self._drain_thread = None
                self._condition.notify_all()

    def _raise_if_interrupted(self) -> None:
        with self._condition:
            if self._state is not _State.RUNNING:
                reason = self._interruption.reason if self._interruption else ""
                raise _SessionInterrupted(reason)

    def execute(self, code: str, *, timeout_s: float) -> CellResult:
        """Execute a cell, retaining variables until cancellation or closure.

        Args:
            code: Python source, limited to 64 KiB of UTF-8.
            timeout_s: Positive wall-clock budget including host tool calls.

        Returns:
            Captured output, exception details, interruption flags, and timing.
        """
        if not isinstance(code, str) or len(code.encode("utf-8")) > MAX_SOURCE_BYTES:
            raise ValueError("Python source must be a string no larger than 64 KiB")
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be positive and finite")
        started = time.monotonic()
        diagnostics_path = self._workspace / "worker.stderr.log"
        with self._condition:
            if self._state is not _State.IDLE:
                raise RuntimeError(
                    {
                        _State.CLOSED: "Code session is closed",
                        _State.STOPPED: "Code session was interrupted; resume it first",
                    }.get(self._state, "A Python cell is already running")
                )
            process = self._process
            startup_offset = None
            if process is None:
                process, startup_offset = self._start(diagnostics_path)
            self._state = _State.RUNNING
            self._cell += 1
            cell = self._cell
        filename = f"cell_{cell:06d}.py"
        timer = threading.Timer(
            timeout_s,
            self._interrupt,
            args=(f"Python cell exceeded {timeout_s:g} seconds",),
            kwargs={"kind": _InterruptKind.TIMEOUT, "cell": cell},
        )
        timer.daemon = True
        timer.start()
        stdout = ""
        stderr = ""
        exception: dict[str, str] | None = None
        finished = False
        try:
            (self._workspace / filename).write_text(code, encoding="utf-8")
            assert process.stdin is not None and process.stdout is not None
            if startup_offset is not None:
                try:
                    ready = read_message(process.stdout)
                except EOFError as exc:
                    message = (
                        "Python worker sandbox failed to start. See worker.stderr.log."
                    )
                    with diagnostics_path.open("rb") as diagnostics:
                        diagnostics.seek(startup_offset)
                        detail = diagnostics.read(MAX_STARTUP_DIAGNOSTIC_BYTES)
                    if detail.strip():
                        message += (
                            "\n" + detail.decode("utf-8", errors="replace").strip()
                        )
                    raise RuntimeError(message) from exc
                parse_ready(ready)
            process.stdin.write(
                encode_execute(
                    ExecuteRequest(
                        code=code,
                        filename=filename,
                        tools=tuple(sorted(self._tools)),
                    )
                )
            )
            process.stdin.flush()
            while True:
                message = read_message(process.stdout)
                self._raise_if_interrupted()
                if message.get("kind") == "result":
                    result = parse_worker_result(message)
                    stdout, stderr = result.stdout, result.stderr
                    if result.exception is not None:
                        exception = result.exception.to_payload()
                    break
                call = parse_call(message)
                response, output = self._call(call)
                if response is None:
                    finished = True
                    assert output is not None
                    stdout, stderr = output.stdout, output.stderr
                    break
                process.stdin.write(response)
                process.stdin.flush()
        except _SessionInterrupted:
            pass
        except Exception as exc:
            with self._condition:
                already_interrupting = self._state is not _State.RUNNING
            if not already_interrupting:
                self._interrupt(
                    "Python worker failed; namespace was discarded",
                    kind=_InterruptKind.FAILURE,
                )
                exception = {
                    "type": type(exc).__name__,
                    "message": str(exc)[:8000],
                    "traceback": "",
                }
        except BaseException:
            self._interrupt(
                "Python worker failed; namespace was discarded",
                kind=_InterruptKind.FAILURE,
            )
            raise
        finally:
            timer.cancel()
            timer.join(timeout=self._drain_timeout_s)
            if timer.is_alive():
                raise CodeSessionTimeout(
                    "Timed out waiting for the Python cell timeout handler"
                )
            with self._condition:
                interrupted = self._state is _State.STOPPING
                interruption = self._interruption
                if not interrupted:
                    self._state = _State.IDLE
                    self._condition.notify_all()
            if finished:
                process.kill()
                self._reap(process)
            if interrupted:
                kind = (
                    interruption.kind
                    if interruption is not None
                    else _InterruptKind.FAILURE
                )
                reason = interruption.reason if interruption is not None else ""
                if kind is _InterruptKind.TIMEOUT:
                    exception = {
                        "type": "TimeoutError",
                        "message": reason,
                        "traceback": "",
                    }
                elif kind is _InterruptKind.CANCELLED:
                    exception = {
                        "type": "InterruptedError",
                        "message": reason,
                        "traceback": "",
                    }
                if not finished:
                    self._reap(process)
                with self._condition:
                    self._state = _State.STOPPED
                    self._condition.notify_all()
            elapsed_s = time.monotonic() - started
            return CellResult(
                stdout=stdout,
                stderr=stderr,
                exception=exception,
                interrupted=interrupted,
                timed_out=interrupted
                and interruption is not None
                and interruption.kind is _InterruptKind.TIMEOUT,
                namespace_reset=interrupted,
                cell=cell,
                source_file=filename,
                elapsed_s=elapsed_s,
            )

    def _call(
        self, call: HostCall
    ) -> tuple[bytes | None, OutputSnapshot | None]:
        if call.name not in self._tools:
            raise ProtocolError(f"Unregistered Python tool: {call.name}")
        result: dict[str, Any] | None = None
        error: tuple[str, str, bool] | None = None
        try:
            result = self._dispatch(call.name, call.arguments)
        except CellAbort as exc:
            error = (type(exc).__name__, str(exc), True)
        except Exception as exc:
            error = (type(exc).__name__, str(exc), False)
        self._raise_if_interrupted()
        if error is not None:
            return encode_return_error(*error), None
        if result is None:
            if call.output is None:
                raise ProtocolError(
                    "Host ended a cell without a finish output snapshot"
                )
            return None, call.output
        return encode_return_data(result), None

    def cancel(self) -> None:
        """Kill Python, invalidating the persistent namespace."""
        self._interrupt(
            "Python execution cancelled; namespace was discarded",
            kind=_InterruptKind.CANCELLED,
            raise_error=True,
        )

    def _reap(self, process: subprocess.Popen[bytes]) -> None:
        process.wait()
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    # A killed worker may leave buffered stdin bytes unwritten.
                    pass
        with self._condition:
            if self._process is process:
                self._process = None

    def resume(self) -> None:
        """Start a fresh namespace after a drained interruption."""
        with self._condition:
            if self._draining or self._state in (
                _State.RUNNING,
                _State.STOPPING,
                _State.CLOSED,
            ):
                raise RuntimeError("Cannot resume a closed or active code session")
            if self._state is _State.IDLE:
                return
            process = self._process
        if process is not None:
            self._reap(process)
        with self._condition:
            if self._state is _State.STOPPED:
                self._state = _State.IDLE
                self._interruption = None
                self._drain_error = None

    def close(self) -> None:
        """Stop and reap the Python process; this session cannot be reused."""
        error: BaseException | None = None
        try:
            self.cancel()
        except BaseException as exc:
            error = exc
        try:
            with self._condition:
                drained = self._condition.wait_for(
                    lambda: (
                        not self._draining
                        and self._state not in (_State.RUNNING, _State.STOPPING)
                    ),
                    timeout=self._drain_timeout_s,
                )
                if not drained:
                    raise CodeSessionTimeout(
                        "Timed out waiting for the Python worker to stop"
                    )
                self._state = _State.CLOSED
                process = self._process
            if process is not None:
                self._reap(process)
        except BaseException as exc:
            if error is None:
                error = exc
            else:
                logger.exception("Secondary error while closing the code session")
        if error is not None:
            raise error
