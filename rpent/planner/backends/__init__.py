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

"""Planner backends with lazy concrete exports to avoid eager ``pydantic_ai`` loads."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rpent.planner.backends.base import BackendResult, CaptureHook, PlannerBackend

if TYPE_CHECKING:
    from rpent.planner.backends.codex import CodexBackend
    from rpent.planner.backends.openai import OpenAIBackend
    from rpent.planner.backends.pydantic_ai import PydanticAIBackend

__all__ = [
    "BackendResult",
    "CaptureHook",
    "CodexBackend",
    "OpenAIBackend",
    "PlannerBackend",
    "PydanticAIBackend",
]


def __getattr__(name: str) -> Any:
    if name == "OpenAIBackend":
        from rpent.planner.backends.openai import OpenAIBackend

        return OpenAIBackend
    if name == "PydanticAIBackend":
        from rpent.planner.backends.pydantic_ai import PydanticAIBackend

        return PydanticAIBackend
    if name == "CodexBackend":
        from rpent.planner.backends.codex import CodexBackend

        return CodexBackend
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
