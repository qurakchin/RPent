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

"""Unified stateless single-cell-per-turn planner components."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rpent.planner.stateless.contracts import (
        BackendTurnResult,
        CodeSubmission,
        StatelessBackend,
        ToolCallRecord,
    )
    from rpent.planner.stateless.loop import StatelessCodeLoop, build_stateless_planner
    from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools

__all__ = [
    "BackendTurnResult",
    "CodeSubmission",
    "StatelessBackend",
    "StatelessCodeLoop",
    "StatelessCodePolicyTools",
    "ToolCallRecord",
    "build_stateless_planner",
]

_EXPORTS: dict[str, str] = {
    "BackendTurnResult": "rpent.planner.stateless.contracts",
    "CodeSubmission": "rpent.planner.stateless.contracts",
    "StatelessBackend": "rpent.planner.stateless.contracts",
    "ToolCallRecord": "rpent.planner.stateless.contracts",
    "StatelessCodeLoop": "rpent.planner.stateless.loop",
    "build_stateless_planner": "rpent.planner.stateless.loop",
    "StatelessCodePolicyTools": "rpent.planner.stateless.policy_tools",
}


def __getattr__(name: str) -> Any:
    """Lazily resolve public stateless planner exports."""
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return the sorted public exports for introspection."""
    return sorted(__all__)
