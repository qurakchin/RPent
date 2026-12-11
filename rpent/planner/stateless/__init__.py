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

"""Stateless single-cell-per-turn planner components."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rpent.planner.stateless.codex_driver import (
        build_stateless_codex_config,
        run_stateless_codex,
    )
    from rpent.planner.stateless.compaction import StatelessCompaction
    from rpent.planner.stateless.history import CellRecord, HistoryStore
    from rpent.planner.stateless.observation import (
        ObservationCollector,
        ObservationSnapshot,
        TurnImage,
    )
    from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools

__all__ = [
    "CellRecord",
    "HistoryStore",
    "ObservationCollector",
    "ObservationSnapshot",
    "StatelessCodePolicyTools",
    "StatelessCompaction",
    "TurnImage",
    "build_stateless_codex_config",
    "run_stateless_codex",
]

_EXPORTS: dict[str, str] = {
    "CellRecord": "rpent.planner.stateless.history",
    "HistoryStore": "rpent.planner.stateless.history",
    "ObservationCollector": "rpent.planner.stateless.observation",
    "ObservationSnapshot": "rpent.planner.stateless.observation",
    "TurnImage": "rpent.planner.stateless.observation",
    "StatelessCodePolicyTools": "rpent.planner.stateless.policy_tools",
    "StatelessCompaction": "rpent.planner.stateless.compaction",
    "build_stateless_codex_config": "rpent.planner.stateless.codex_driver",
    "run_stateless_codex": "rpent.planner.stateless.codex_driver",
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
