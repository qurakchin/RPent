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

"""Contracts, validation, submission gate, and budgets for stateless code policy."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from rpent.code_policy.runtime import MAX_SOURCE_BYTES

if TYPE_CHECKING:
    from rpent.session.env_capture import ToolCallCapture

PYTHON_TOOL_NAME = "python"
DEFAULT_MAX_INPUT_TOKENS = 300_000
DEFAULT_MAX_CELLS = 120
DEFAULT_STATELESS_CODE_TIMEOUT_S = 600.0
DEFAULT_STATELESS_CODE_MAX_CALLS = 32
DEFAULT_MAX_SUBMISSION_RETRIES = 3
DEFAULT_CODEX_TURN_TIMEOUT_S = 1800.0
IMAGE_TOKEN_ESTIMATE = 1200
_MAX_INLINE_ARRAY_SIZE = 64

PYTHON_TOOL_DESCRIPTION = (
    "Submit exactly one complete Python cell. This only validates and queues "
    "code; accepted is NOT an execution result. The host ends this model turn, "
    "then executes the cell. Results and current images arrive in the next "
    "decision. Do not resubmit accepted code."
)

PYTHON_TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "code": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_SOURCE_BYTES,
        }
    },
    "required": ["code"],
    "additionalProperties": False,
}


class InputTokenBudgetExceeded(Exception):
    """Raised before a model request when estimated input tokens exceed budget."""

    def __init__(
        self,
        *,
        estimated_tokens: int,
        limit: int,
        partial_result: BackendTurnResult | None = None,
    ) -> None:
        self.estimated_tokens = estimated_tokens
        self.limit = limit
        self.partial_result = partial_result
        super().__init__(
            f"token_window_exceeded: estimated_input_tokens={estimated_tokens} "
            f"limit={limit}"
        )


def estimate_tokens(*text_parts: str, image_count: int = 0) -> int:
    """Estimate input tokens as UTF-8 bytes ``// 3`` plus per-image token allowance."""
    return (
        sum(len(part.encode("utf-8")) for part in text_parts if part) // 3
        + max(0, image_count) * IMAGE_TOKEN_ESTIMATE
    )


def _array_size(value: Any) -> int | None:
    size = getattr(value, "size", None)
    if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
        return size
    try:
        shape = tuple(value.shape)
    except TypeError:
        return None
    total = 1
    for dim in shape:
        if not isinstance(dim, int) or isinstance(dim, bool) or dim < 0:
            return None
        total *= dim
    return total


def _format_array_placeholder(value: Any) -> str:
    try:
        shape: Any = tuple(value.shape)
    except TypeError:
        shape = getattr(value, "shape", "?")
    dtype = getattr(value, "dtype", "?")
    return f"<ndarray shape={shape} dtype={dtype}>"


def sanitize_json_value(
    value: Any, *, strip_keys: frozenset[str] = frozenset()
) -> Any:
    """Recursively sanitize a value for strict JSON serialization."""
    if (
        value is None
        or isinstance(value, (str, int, bool))
        or (isinstance(value, float) and math.isfinite(value))
    ):
        return value
    if isinstance(value, float):
        return str(value)
    if isinstance(value, Mapping):
        return {
            str(key): sanitize_json_value(item, strip_keys=strip_keys)
            for key, item in value.items()
            if str(key) not in strip_keys
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_json_value(item, strip_keys=strip_keys) for item in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<bytes len={len(value)}>"
    if hasattr(value, "shape") and hasattr(value, "dtype"):
        size = _array_size(value)
        if size is None or size > _MAX_INLINE_ARRAY_SIZE:
            return _format_array_placeholder(value)
        tolist = getattr(value, "tolist", None)
        if callable(tolist):
            try:
                return sanitize_json_value(tolist(), strip_keys=strip_keys)
            except Exception:
                return _format_array_placeholder(value)
        return _format_array_placeholder(value)
    try:
        return deepcopy(value)
    except Exception:
        return str(value)


def infer_image_media_type(data: bytes, *, fallback_name: str | None = None) -> str:
    """Infer MIME media type from image header magic bytes or filename suffix."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if fallback_name is not None:
        suffix = Path(fallback_name).suffix.lower()
        if suffix in {".jpg", ".jpeg"}:
            return "image/jpeg"
        if suffix == ".gif":
            return "image/gif"
        if suffix == ".webp":
            return "image/webp"
    return "image/png"


def validate_program(value: Any) -> str:
    """Validate one ``python(code=...)`` submission payload without executing it.

    Checks:
    1. ``value`` is a dict with strictly one key ``"code"`` (no extra fields).
    2. ``code`` is a non-empty ``str`` whose UTF-8 encoding is at most 64 KiB.
    3. ``compile(code, "<python_cell>", "exec")`` succeeds cleanly.
    """
    if not isinstance(value, dict):
        raise ValueError("python tool arguments must be a JSON object")
    keys = set(value.keys())
    if "code" not in keys:
        raise ValueError("missing required field: code")
    extra = sorted(keys - {"code"})
    if extra:
        raise ValueError(f"unexpected argument(s): {', '.join(extra)}")
    code = value["code"]
    if not isinstance(code, str):
        raise TypeError("code must be a string")
    if len(code) < 1:
        raise ValueError("code must be a non-empty string")
    if len(code.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise ValueError("Python source must be no larger than 64 KiB")
    compile(code, "<python_cell>", "exec")
    return code


class CodeSubmission:
    """Thread-safe single-cell validator and acceptance gate for one model turn."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open = False
        self._turn = 0
        self._next_cell_index = 1
        self.value: dict[str, Any] | None = None
        self.accepted: dict[str, Any] | None = None
        self.attempts: list[dict[str, Any]] = []

    def begin(self, *, turn: int, next_cell_index: int) -> None:
        with self._lock:
            self._open = True
            self._turn = turn
            self._next_cell_index = next_cell_index
            self.value = None
            self.accepted = None
            self.attempts = []

    def close(self) -> None:
        with self._lock:
            self._open = False

    def submit(self, name: str, value: Any) -> dict[str, Any]:
        """Validate and accept at most one ``python(code=...)`` cell for this turn."""
        with self._lock:
            if name != PYTHON_TOOL_NAME or not self._open or self.accepted is not None:
                return {
                    "accepted": False,
                    "error": "submission closed; only one cell may be accepted per decision",
                    "motion_attempted": False,
                }
            try:
                validate_program(value)
            except (ValueError, TypeError, SyntaxError) as exc:
                receipt = {
                    "accepted": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "motion_attempted": False,
                }
                self.attempts.append(
                    {"arguments": deepcopy(value), "result": deepcopy(receipt)}
                )
                return receipt

            cell_id = f"cell_{self._next_cell_index:06d}"
            accepted = {
                "accepted": True,
                "cell_id": cell_id,
                "planner_turn": self._turn,
                "motion_attempted": False,
                "execution": "pending_host_execution",
            }
            self.value = deepcopy(value)
            self.accepted = accepted
            self._open = False
            return deepcopy(accepted)


@dataclass(frozen=True)
class TurnImage:
    """One labeled camera image sent to the model on a stateless turn."""

    label: str
    data: bytes
    media_type: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.media_type:
            object.__setattr__(self, "media_type", infer_image_media_type(self.data))


@dataclass(frozen=True)
class ToolCallRecord:
    """Recorded outcome of one operator tool call executed during a model turn."""

    turn: int
    tool_name: str
    arguments: dict[str, Any]
    result: Any
    is_error: bool = False


@dataclass(frozen=True)
class BackendTurnResult:
    """Structured outcome of a single stateless model submission turn."""

    code: str | None
    accepted_cell: dict[str, Any] | None = None
    tool_call_id: str | None = None
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0
    requests: int = 0
    submission_attempts: tuple[dict[str, Any], ...] = ()
    operator_tool_calls: tuple[ToolCallRecord, ...] = ()
    status: str = "completed"
    error: str | None = None
    retryable: bool = False
    is_capacity: bool = False
    assistant_text: str | None = None
    elapsed_s: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)
    accepted_tool_capture: ToolCallCapture | None = field(default=None, repr=False)


class StatelessBackend(Protocol):
    """Async protocol implemented by model transports driving ``StatelessCodeLoop``."""

    transport_name: str
    model_name: str
    supports_operator_tools: bool

    def validate_policy_tools(self, policy_tools: Any) -> None:
        """Validate backend compatibility with the configured policy tools."""
        ...

    def adapt_system_prompt(self, system_prompt: str) -> str:
        """Adapt the base system prompt for this backend's transport semantics."""
        ...

    def attach_capture(self, env_state: Any, conversation_id: str) -> None:
        """Attach optional trace capture for the active run."""
        ...

    async def submit_turn(
        self,
        *,
        turn: int,
        next_cell_index: int,
        system_prompt: str,
        static_user_text: str,
        dynamic_user_text: str,
        images: Sequence[TurnImage],
        timeout_s: float | None = None,
        operator_tools: Sequence[Any] = (),
        execute_operator_tool: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> BackendTurnResult:
        """Run one fresh model turn and return at most one validated Python cell."""
        ...

    def cancel(self) -> None:
        """Cancel an in-flight model submission turn, if any."""
        ...

    async def aclose(self) -> None:
        """Release any persistent client or transport resources."""
        ...
