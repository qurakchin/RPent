# Copyright 2026 The RPent Authors.
# SPDX-License-Identifier: Apache-2.0

"""Strict JSON-line protocol shared by the code-policy host and worker.

Every message is one JSON object on its own line. Host and worker validate
exact key sets and value types on receipt so malformed or forged frames fail
at the boundary instead of leaking into results or tool arguments.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, BinaryIO

MAX_MESSAGE_BYTES = 16 * 1024 * 1024
MAX_EXCEPTION_MESSAGE_CHARS = 8000
MAX_EXCEPTION_TRACEBACK_CHARS = 16000


class ProtocolError(ValueError):
    """An invalid or malformed code-policy protocol message."""


@dataclass(frozen=True, slots=True)
class OutputSnapshot:
    """Buffered stdout/stderr captured when the finish tool is called."""

    stdout: str
    stderr: str

    def to_payload(self) -> dict[str, str]:
        return {"stdout": self.stdout, "stderr": self.stderr}


@dataclass(frozen=True, slots=True)
class HostCall:
    """One worker request to invoke a registered host tool."""

    name: str
    arguments: dict[str, Any]
    output: OutputSnapshot | None = None


@dataclass(frozen=True, slots=True)
class WorkerException:
    """Serialized exception raised by cell source code."""

    type: str
    message: str
    traceback: str

    def to_payload(self) -> dict[str, str]:
        return {
            "type": self.type,
            "message": self.message,
            "traceback": self.traceback,
        }


@dataclass(frozen=True, slots=True)
class WorkerResult:
    """Final cell result emitted by the worker."""

    stdout: str
    stderr: str
    exception: WorkerException | None


@dataclass(frozen=True, slots=True)
class ReturnError:
    """Structured host error returned in response to a tool call."""

    type: str
    message: str
    fatal: bool


@dataclass(frozen=True, slots=True)
class ExecuteRequest:
    """Initial cell request sent from the host to the worker."""

    code: str
    filename: str
    tools: tuple[str, ...]


def encode_message(
    message: Mapping[str, Any],
    *,
    default: Callable[[Any], Any] | None = None,
) -> bytes:
    """Encode one bounded JSON line for the host or worker."""
    data = json.dumps(dict(message), allow_nan=False, default=default).encode() + b"\n"
    if len(data) > MAX_MESSAGE_BYTES:
        raise ProtocolError("Code-policy message exceeds the 16 MiB limit")
    return data


def read_message(stream: BinaryIO) -> dict[str, Any]:
    """Read one bounded JSON object, raising EOFError when the pipe closes."""
    data = stream.readline(MAX_MESSAGE_BYTES + 1)
    if not data:
        raise EOFError("Code-policy peer closed its pipe")
    if len(data) > MAX_MESSAGE_BYTES or not data.endswith(b"\n"):
        raise ProtocolError("Invalid or oversized code-policy message")
    try:
        message = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ProtocolError("Code-policy message is not valid JSON") from exc
    if not isinstance(message, dict):
        raise ProtocolError("Code-policy message must be an object")
    return message


def _expect_keys(
    payload: Any,
    required: set[str],
    *,
    optional: set[str] | frozenset[str] = frozenset(),
    label: str,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ProtocolError(f"{label} must be an object")
    keys = set(payload)
    missing = required - keys
    if missing:
        raise ProtocolError(f"{label} is missing field(s) {sorted(missing)}")
    extra = keys - required - optional
    if extra:
        raise ProtocolError(f"{label} has unexpected field(s) {sorted(extra)}")
    return payload


def _expect_str(value: Any, *, label: str) -> str:
    if not isinstance(value, str):
        raise ProtocolError(f"{label} must be a string")
    return value


def _expect_object(value: Any, *, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProtocolError(f"{label} must be an object")
    return value


def parse_ready(message: Mapping[str, Any]) -> None:
    """Validate the worker's startup confirmation."""
    _expect_keys(message, {"kind"}, label="Python worker ready message")
    if message["kind"] != "ready":
        raise ProtocolError("Expected Python worker ready message")


def encode_execute(request: ExecuteRequest) -> bytes:
    """Encode an execution request for the worker."""
    return encode_message(
        {
            "kind": "execute",
            "code": request.code,
            "filename": request.filename,
            "tools": list(request.tools),
        }
    )


def parse_execute(message: Mapping[str, Any]) -> ExecuteRequest:
    """Validate an execution request inside the worker."""
    _expect_keys(
        message,
        {"kind", "code", "filename", "tools"},
        label="Python execute message",
    )
    if message["kind"] != "execute":
        raise ProtocolError("Expected a Python execution request")
    code = _expect_str(message["code"], label="Python execute code")
    filename = _expect_str(message["filename"], label="Python execute filename")
    raw_tools = message["tools"]
    if not isinstance(raw_tools, list) or not all(
        isinstance(item, str) for item in raw_tools
    ):
        raise ProtocolError("Python execute tools must be a list of strings")
    return ExecuteRequest(code=code, filename=filename, tools=tuple(raw_tools))


def encode_call(
    name: str,
    arguments: dict[str, Any],
    *,
    output: OutputSnapshot | None = None,
    default: Callable[[Any], Any] | None = None,
) -> bytes:
    """Encode a worker tool call, attaching output snapshots for finish."""
    message: dict[str, Any] = {
        "kind": "call",
        "name": name,
        "arguments": arguments,
    }
    if name == "finish":
        if output is None:
            raise ProtocolError("finish calls require an output snapshot")
        message["output"] = output.to_payload()
    elif output is not None:
        raise ProtocolError("Only finish calls may attach output snapshots")
    return encode_message(message, default=default)


def parse_call(message: Mapping[str, Any]) -> HostCall:
    """Validate one worker tool call on the host."""
    _expect_keys(
        message,
        {"kind", "name", "arguments"},
        optional={"output"},
        label="Python worker call",
    )
    if message["kind"] != "call":
        raise ProtocolError("Unexpected Python worker message")
    name = _expect_str(message["name"], label="Python worker tool name")
    if not name:
        raise ProtocolError("Python worker tool name must not be empty")
    arguments = _expect_object(
        message["arguments"], label="Python worker tool arguments"
    )
    output = None
    if "output" in message:
        raw = _expect_keys(
            message["output"],
            {"stdout", "stderr"},
            label="Python worker output snapshot",
        )
        output = OutputSnapshot(
            stdout=_expect_str(raw["stdout"], label="Python worker stdout"),
            stderr=_expect_str(raw["stderr"], label="Python worker stderr"),
        )
    if (name == "finish") != (output is not None):
        raise ProtocolError(
            "Python worker finish calls must carry an output snapshot"
        )
    return HostCall(name=name, arguments=arguments, output=output)


def encode_return_data(data: dict[str, Any]) -> bytes:
    """Encode a successful tool return value for the worker."""
    return encode_message({"kind": "return", "data": data}, default=str)


def encode_return_error(error_type: str, message: str, *, fatal: bool) -> bytes:
    """Encode a structured tool-call error for the worker."""
    return encode_message(
        {
            "kind": "return",
            "error": {
                "type": error_type,
                "message": message,
                "fatal": fatal,
            },
        }
    )


def parse_return(message: Mapping[str, Any]) -> dict[str, Any] | ReturnError:
    """Validate a host response to a worker tool call."""
    _expect_keys(
        message,
        {"kind"},
        optional={"data", "error"},
        label="Python host response",
    )
    if message["kind"] != "return":
        raise ProtocolError("Unexpected host response")
    if "error" in message and "data" in message:
        raise ProtocolError("Python host response must carry data or error")
    if "error" in message:
        raw = _expect_keys(
            message["error"],
            {"type", "message", "fatal"},
            label="Python host error",
        )
        if not isinstance(raw["fatal"], bool):
            raise ProtocolError("Python host error fatal must be a boolean")
        return ReturnError(
            type=_expect_str(raw["type"], label="Python host error type"),
            message=_expect_str(raw["message"], label="Python host error message"),
            fatal=raw["fatal"],
        )
    if "data" not in message:
        raise ProtocolError("Python host response must carry data or error")
    return _expect_object(message["data"], label="Python host response data")


def encode_worker_result(result: WorkerResult) -> bytes:
    """Encode a final worker cell result."""
    exception = result.exception.to_payload() if result.exception is not None else None
    return encode_message(
        {
            "kind": "result",
            "result": {
                "stdout": result.stdout,
                "stderr": result.stderr,
                "exception": exception,
            },
        }
    )


def parse_worker_result(message: Mapping[str, Any]) -> WorkerResult:
    """Validate a final worker cell result on the host."""
    _expect_keys(message, {"kind", "result"}, label="Python worker result message")
    if message["kind"] != "result":
        raise ProtocolError("Unexpected Python worker message")
    payload = _expect_keys(
        message["result"],
        {"stdout", "stderr", "exception"},
        label="Python worker result",
    )
    stdout = _expect_str(payload["stdout"], label="Python worker stdout")
    stderr = _expect_str(payload["stderr"], label="Python worker stderr")
    raw_exception = payload["exception"]
    exception = None
    if raw_exception is not None:
        detail = _expect_keys(
            raw_exception,
            {"type", "message", "traceback"},
            label="Python worker exception",
        )
        exception = WorkerException(
            type=_expect_str(detail["type"], label="Python worker exception type"),
            message=_expect_str(
                detail["message"], label="Python worker exception message"
            ),
            traceback=_expect_str(
                detail["traceback"], label="Python worker exception traceback"
            ),
        )
    return WorkerResult(stdout=stdout, stderr=stderr, exception=exception)
