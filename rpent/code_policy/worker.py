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

"""Execute persistent Python cells with a generic proxy to registered tools."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import io
import os
import signal
import sys
import traceback
from typing import Any, BinaryIO

try:  # Imported as part of the package during tests and host startup.
    from .protocol import (
        MAX_EXCEPTION_MESSAGE_CHARS,
        MAX_EXCEPTION_TRACEBACK_CHARS,
        MAX_MESSAGE_BYTES,
        OutputSnapshot,
        ReturnError,
        WorkerException,
        WorkerResult,
        encode_call,
        encode_message,
        encode_worker_result,
        parse_execute,
        parse_return,
        read_message,
    )
except ImportError:  # Executed as a standalone worker script inside the sandbox.
    from protocol import (  # type: ignore[no-redef]
        MAX_EXCEPTION_MESSAGE_CHARS,
        MAX_EXCEPTION_TRACEBACK_CHARS,
        MAX_MESSAGE_BYTES,
        OutputSnapshot,
        ReturnError,
        WorkerException,
        WorkerResult,
        encode_call,
        encode_message,
        encode_worker_result,
        parse_execute,
        parse_return,
        read_message,
    )

MAX_OUTPUT_BYTES = 24 * 1024

__all__ = [
    "MAX_MESSAGE_BYTES",
    "MAX_OUTPUT_BYTES",
    "PolicyAbort",
    "_Output",
    "_Robot",
    "encode_message",
    "main",
    "read_message",
]


class PolicyAbort(BaseException):
    """Fatal host-side abort that terminates the current cell."""


class _SeccompComparison(ctypes.Structure):
    _fields_ = [
        ("argument", ctypes.c_uint),
        ("operator", ctypes.c_int),
        ("mask", ctypes.c_uint64),
        ("value", ctypes.c_uint64),
    ]


def _restrict_worker(parent_pid: int) -> None:
    """Restrict operations that the filesystem sandbox cannot scope."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent_pid:
        raise RuntimeError("Cannot bind the Python worker lifetime to RPent")

    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = (ctypes.c_uint32,)
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_release.argtypes = (ctypes.c_void_p,)
    seccomp.seccomp_load.argtypes = (ctypes.c_void_p,)
    seccomp.seccomp_syscall_resolve_name.argtypes = (ctypes.c_char_p,)
    seccomp.seccomp_rule_add_array.argtypes = (
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.POINTER(_SeccompComparison),
    )
    context = seccomp.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not context:
        raise RuntimeError("Cannot initialize the Python worker seccomp policy")

    def deny(
        name: str, error: int, comparison: _SeccompComparison | None = None
    ) -> None:
        syscall = seccomp.seccomp_syscall_resolve_name(name.encode("ascii"))
        if (
            syscall != -1
            and seccomp.seccomp_rule_add_array(
                context,
                0x00050000 | error,
                syscall,
                int(comparison is not None),
                ctypes.byref(comparison) if comparison is not None else None,
            )
            < 0
        ):
            raise RuntimeError(f"Cannot restrict Python worker syscall {name}")

    try:
        for syscall in (
            "socket",
            "socketpair",
            "fork",
            "vfork",
            "execve",
            "execveat",
            "ptrace",
            "process_vm_readv",
            "process_vm_writev",
            "pidfd_getfd",
            "unshare",
            "setns",
            "io_uring_setup",
            "kill",
            "tkill",
            "tgkill",
            "pidfd_send_signal",
            "rt_sigqueueinfo",
            "rt_tgsigqueueinfo",
        ):
            deny(syscall, errno.EPERM)
        for syscall in (
            "bpf",
            "personality",
            "keyctl",
            "add_key",
            "request_key",
            "mount",
            "init_module",
            "delete_module",
            "kexec_load",
            "acct",
            "syslog",
        ):
            deny(syscall, errno.EPERM)
        # Landlock does not restrict file metadata changes.
        for syscall in (
            "chmod",
            "fchmod",
            "fchmodat",
            "fchmodat2",
            "chown",
            "lchown",
            "fchown",
            "fchownat",
            "setxattr",
            "lsetxattr",
            "fsetxattr",
            "removexattr",
            "lremovexattr",
            "fremovexattr",
            "utime",
            "utimes",
            "futimesat",
            "utimensat",
        ):
            deny(syscall, errno.EPERM)
        deny("prctl", errno.EPERM, _SeccompComparison(0, 4, 1, 0))  # PR_SET_PDEATHSIG
        # GLIBC retries clone3 with clone on ENOSYS. Allow threads through clone.
        deny("clone3", errno.ENOSYS)
        deny("clone", errno.EPERM, _SeccompComparison(0, 7, 0x10000, 0))
        if seccomp.seccomp_load(context) < 0:
            raise RuntimeError("Cannot apply the Python worker seccomp policy")
    finally:
        seccomp.seccomp_release(context)


class _Output(io.TextIOBase):
    def __init__(self) -> None:
        self.parts: list[str] = []
        self.remaining = MAX_OUTPUT_BYTES
        self.truncated = False

    def write(self, text: str) -> int:
        encoded = text.encode("utf-8", errors="replace")
        if len(encoded) > self.remaining:
            self.truncated = True
        if self.remaining:
            self.parts.append(
                encoded[: self.remaining].decode("utf-8", errors="ignore")
            )
            self.remaining -= min(self.remaining, len(encoded))
        return len(text)

    def getvalue(self) -> str:
        return "".join(self.parts) + ("\n[output truncated]" if self.truncated else "")


class _Channel:
    def __init__(self) -> None:
        self.input: BinaryIO = sys.stdin.buffer
        self.stdout = _Output()
        self.stderr = _Output()
        # Native libraries may write to fd 1. Keep those writes off the protocol.
        self.output = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())

    def send(self, message: dict[str, Any]) -> None:
        self.output.write(encode_message(message, default=_json_value))
        self.output.flush()

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        output = (
            OutputSnapshot(self.stdout.getvalue(), self.stderr.getvalue())
            if name == "finish"
            else None
        )
        self.output.write(
            encode_call(name, arguments, output=output, default=_json_value)
        )
        self.output.flush()
        response = read_message(self.input)
        reply = parse_return(response)
        if isinstance(reply, ReturnError):
            if reply.fatal:
                abort_type = (
                    reply.type
                    if reply.type.isidentifier() and not reply.type.startswith("__")
                    else "PolicyAbort"
                )
                abort_class = type(abort_type, (PolicyAbort,), {})
                raise abort_class(reply.message)
            raise RuntimeError(
                f"{reply.type}: {reply.message}" if reply.type else reply.message
            )
        return reply


def _json_value(value: Any) -> Any:
    if type(value).__module__.split(".", 1)[0] == "numpy":
        import numpy as np

        if isinstance(value, np.ndarray):
            return value.tolist()
        if isinstance(value, np.generic):
            return value.item()
    raise TypeError(f"Tool arguments cannot serialize {type(value).__name__}")


class _Robot:
    """Resolve registered tool names without robot-specific wrappers."""

    def __init__(self, channel: _Channel, names: tuple[str, ...]) -> None:
        self._channel = channel
        self._names = frozenset(names)

    def __getattr__(self, name: str) -> Any:
        if name not in self._names or name.startswith("_"):
            raise AttributeError(f"No Python robot tool {name!r}")

        def call(**arguments: Any) -> dict[str, Any]:
            return self._channel.call(name, arguments)

        return call

    def __dir__(self) -> list[str]:
        return sorted(self._names)


def main() -> None:
    """Serve sequential cells until the host closes its pipe or kills the worker."""
    if len(sys.argv) != 3:
        raise RuntimeError(
            "Expected the RPent parent process ID and Python package directory"
        )
    _restrict_worker(int(sys.argv[1]))
    sys.path.append(sys.argv[2])
    os.environ["HOME"] = os.getcwd()
    channel = _Channel()
    channel.send({"kind": "ready"})
    namespace: dict[str, Any] = {"__name__": "__policy__"}
    while True:
        try:
            message = read_message(channel.input)
        except EOFError:
            return
        request = parse_execute(message)
        channel.stdout, channel.stderr = _Output(), _Output()
        namespace["robo"] = _Robot(channel, request.tools)
        exception: WorkerException | None = None
        with (
            contextlib.redirect_stdout(channel.stdout),
            contextlib.redirect_stderr(channel.stderr),
        ):
            try:
                exec(compile(request.code, request.filename, "exec"), namespace)
            except BaseException as exc:
                exception = WorkerException(
                    type=type(exc).__name__,
                    message=str(exc)[:MAX_EXCEPTION_MESSAGE_CHARS],
                    traceback=traceback.format_exc(limit=12)[
                        -MAX_EXCEPTION_TRACEBACK_CHARS:
                    ],
                )
        result = WorkerResult(
            stdout=channel.stdout.getvalue(),
            stderr=channel.stderr.getvalue(),
            exception=exception,
        )
        channel.output.write(encode_worker_result(result))
        channel.output.flush()


if __name__ == "__main__":
    main()
