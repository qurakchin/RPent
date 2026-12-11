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

"""Read-only observation snapshot collection for stateless planner turns."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rpent.tools.toolkit import Toolkit

_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg"})
_MAX_STRING_CHARS = 500
_MAX_LIST_ITEMS = 32
_MAX_SUMMARY_CHARS = 4000


@dataclass(frozen=True)
class TurnImage:
    """One camera image attached to a stateless planner turn."""

    label: str
    image_bytes: bytes
    media_type: str = "image/png"


@dataclass(frozen=True)
class ObservationSnapshot:
    """Compact text summary and current camera images for one turn."""

    summary: str
    images: tuple[TurnImage, ...] = ()
    step_idx: int | None = None


def _media_type_for(name: str) -> str:
    suffix = Path(name).suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        return "image/jpeg"
    return "image/png"


def _compact_value(value: Any, *, depth: int = 0) -> Any:
    if depth >= 4:
        return "..."
    if isinstance(value, str):
        if len(value) <= _MAX_STRING_CHARS:
            return value
        return value[:_MAX_STRING_CHARS].rstrip() + "... [truncated]"
    if isinstance(value, Mapping):
        return {
            str(k): _compact_value(v, depth=depth + 1)
            for k, v in value.items()
            if k not in {"image", "images"}
        }
    if isinstance(value, (list, tuple)):
        if len(value) <= _MAX_LIST_ITEMS:
            return [_compact_value(item, depth=depth + 1) for item in value]
        items = [
            _compact_value(item, depth=depth + 1) for item in value[:_MAX_LIST_ITEMS]
        ]
        items.append(f"... ({len(value) - _MAX_LIST_ITEMS} more items)")
        return items
    return value


class ObservationCollector:
    """Collect the latest environment observation and images without mutating state."""

    def __init__(
        self,
        toolkit: Toolkit,
        *,
        no_images: bool = False,
        max_images: int = 8,
        max_total_image_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        self._toolkit = toolkit
        self._no_images = no_images
        self._max_images = max_images
        self._max_total_image_bytes = max_total_image_bytes

    def collect(self) -> ObservationSnapshot:
        """Read the latest step record and image artifacts from toolkit state."""
        try:
            state = self._toolkit.state
        except RuntimeError:
            state = None
        if state is None:
            return ObservationSnapshot(
                summary="No environment state available.",
                images=(),
                step_idx=None,
            )

        record = self._latest_record(state)
        if record is None:
            return ObservationSnapshot(
                summary="No observation steps recorded yet.",
                images=(),
                step_idx=None,
            )

        blob = _compact_value(record.to_blob())
        summary = json.dumps(
            blob,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            default=str,
        )
        if len(summary) > _MAX_SUMMARY_CHARS:
            summary = summary[:_MAX_SUMMARY_CHARS].rstrip() + "\n... [truncated]"

        images: list[TurnImage] = []
        if not self._no_images and self._max_images > 0:
            total_bytes = 0
            for name in sorted(record.artifacts):
                if len(images) >= self._max_images:
                    break
                if Path(name).suffix.lower() not in _IMAGE_SUFFIXES:
                    continue
                try:
                    raw = state.load_bytes(name, step=record.step_idx)
                except (FileNotFoundError, OSError):
                    continue
                if total_bytes + len(raw) > self._max_total_image_bytes:
                    continue
                total_bytes += len(raw)
                images.append(
                    TurnImage(
                        label=f"Current camera: {Path(name).stem}",
                        image_bytes=raw,
                        media_type=_media_type_for(name),
                    )
                )

        return ObservationSnapshot(
            summary=summary,
            images=tuple(images),
            step_idx=record.step_idx,
        )

    @staticmethod
    def _latest_record(state: Any) -> Any | None:
        if hasattr(state, "latest_record"):
            return state.latest_record()
        if hasattr(state, "get"):
            try:
                return state.get(-1)
            except LookupError:
                return None
        return None
