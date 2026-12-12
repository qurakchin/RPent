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

"""Transport backends for the unified stateless code loop."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rpent.planner.stateless.backends.api import ApiStatelessBackend
    from rpent.planner.stateless.backends.codex import CodexStatelessBackend

__all__ = ["ApiStatelessBackend", "CodexStatelessBackend"]

_EXPORTS: dict[str, str] = {
    "ApiStatelessBackend": "rpent.planner.stateless.backends.api",
    "CodexStatelessBackend": "rpent.planner.stateless.backends.codex",
}


def __getattr__(name: str) -> Any:
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value
