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

"""Read-only observation snapshot collection and camera-label matching."""

from __future__ import annotations

import json
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rpent.tools.base import ToolResult
from rpent.tools.toolkit import Toolkit

if TYPE_CHECKING:
    from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools

_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
_IMAGE_KEYS = frozenset({"image", "images"})
_MAX_INLINE_ARRAY_SIZE = 64


def infer_image_media_type(data: bytes, *, fallback_name: str | None = None) -> str:
    """Infer MIME media type from image header magic bytes."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if fallback_name is not None:
        suffix = Path(fallback_name).suffix.lower()
        if suffix in {".jpg", ".jpeg"}:
            return "image/jpeg"
        if suffix == ".gif":
            return "image/gif"
        if suffix == ".webp":
            return "image/webp"
    return "image/png"


@dataclass(frozen=True)
class TurnImage:
    """One labeled camera image attached to a stateless planner turn."""

    label: str
    data: bytes
    media_type: str = "image/png"

    @property
    def image_bytes(self) -> bytes:
        """Backward-compatible alias for ``data``."""
        return self.data


@dataclass(frozen=True)
class ObservationSnapshot:
    """Full normalized state dict, serialized text, and camera images for one turn."""

    state: dict[str, Any] | None
    text: str
    images: tuple[TurnImage, ...] = ()
    step_index: int | None = None

    @property
    def summary(self) -> str:
        """Backward-compatible alias for ``text``."""
        return self.text

    @property
    def step_idx(self) -> int | None:
        """Backward-compatible alias for ``step_index``."""
        return self.step_index


def _format_array_placeholder(value: Any) -> str:
    try:
        shape: Any = tuple(value.shape)
    except TypeError:
        shape = value.shape
    return f"<ndarray shape={shape} dtype={value.dtype}>"


def _array_size(value: Any) -> int | None:
    size = getattr(value, "size", None)
    if isinstance(size, int) and not isinstance(size, bool):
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


def _strip_image_fields(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _strip_image_fields(item)
            for key, item in value.items()
            if key not in _IMAGE_KEYS
        }
    if isinstance(value, list):
        return [_strip_image_fields(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_image_fields(item) for item in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<bytes len={len(value)}>"
    if hasattr(value, "shape") and hasattr(value, "dtype"):
        size = _array_size(value)
        if size is None or size > _MAX_INLINE_ARRAY_SIZE:
            return _format_array_placeholder(value)
        tolist = getattr(value, "tolist", None)
        if callable(tolist):
            try:
                return _strip_image_fields(tolist())
            except Exception:
                return _format_array_placeholder(value)
        return _format_array_placeholder(value)
    return deepcopy(value)


def _format_camera_label(meta: Mapping[str, Any], index: int) -> str:
    custom_label = meta.get("label")
    if isinstance(custom_label, str) and custom_label.strip():
        return custom_label
    camera = str(meta.get("camera") or f"camera_{index}")
    robot_camera = meta.get("robot_camera")
    display_camera = (
        f"{camera} ({robot_camera})"
        if isinstance(robot_camera, str) and robot_camera and robot_camera != camera
        else camera
    )
    return f"Current camera: {display_camera}"


def _match_image_artifacts_by_bytes(
    images: list[bytes],
    *,
    env_state: Any | None,
    step_idx: int | None,
) -> list[dict[str, Any]]:
    """Match returned image bytes to EnvState artifact filenames for a single step."""
    if env_state is None or not images:
        return []
    try:
        record = (
            env_state.get(step_idx)
            if step_idx is not None
            else _latest_record(env_state)
        )
    except LookupError:
        return []
    if record is None:
        return []
    by_bytes: dict[bytes, list[str]] = {}
    for name in sorted(record.artifacts):
        if Path(name).suffix.lower() not in _IMAGE_SUFFIXES:
            continue
        try:
            raw = env_state.load_bytes(name, step=record.step_idx)
        except (FileNotFoundError, OSError):
            continue
        by_bytes.setdefault(raw, []).append(Path(name).stem)
    return [
        {"camera": stems[0]}
        if (stems := by_bytes.get(img_bytes)) and len(stems) == 1
        else {}
        for img_bytes in images
    ]


def _latest_record(state: Any) -> Any | None:
    if hasattr(state, "latest_record"):
        return state.latest_record()
    if hasattr(state, "get"):
        try:
            return state.get(-1)
        except LookupError:
            return None
    return None


def extract_observation(
    result: ToolResult,
    *,
    no_images: bool,
    env_state: Any | None = None,
    max_images: int = 8,
    max_total_image_bytes: int = 16 * 1024 * 1024,
) -> tuple[dict[str, Any], list[TurnImage], int | None]:
    """Extract normalized state dict, labeled turn images, and step index from a tool result."""
    data = result.data if isinstance(result.data, Mapping) else {}
    if isinstance(data.get("state"), Mapping) and set(data.keys()) <= {
        "state",
        "images",
    }:
        obs_state = _strip_image_fields(dict(data["state"]))
    else:
        obs_state = _strip_image_fields(
            {key: value for key, value in data.items() if key not in _IMAGE_KEYS}
        )

    raw_step = data.get("step")
    step_idx = raw_step if type(raw_step) is int else None
    if step_idx is None and env_state is not None:
        latest = _latest_record(env_state)
        if latest is not None:
            step_idx = getattr(latest, "step_idx", None)

    images_meta = data.get("images")
    raw_meta_list: list[Any] = images_meta if isinstance(images_meta, list) else []
    byte_matched: list[dict[str, Any]] | None = None
    if not no_images and result.images and env_state is not None:
        byte_matched = _match_image_artifacts_by_bytes(
            result.images, env_state=env_state, step_idx=step_idx
        )

    turn_images: list[TurnImage] = []
    if not no_images and result.images and max_images > 0:
        total_bytes = 0
        for index, img_bytes in enumerate(result.images):
            if len(turn_images) >= max_images:
                break
            if not img_bytes:
                continue
            if total_bytes + len(img_bytes) > max_total_image_bytes:
                continue
            meta = (
                dict(raw_meta_list[index])
                if index < len(raw_meta_list)
                and isinstance(raw_meta_list[index], Mapping)
                else {}
            )
            if byte_matched is not None:
                matched = byte_matched[index] if index < len(byte_matched) else {}
                matched_stem = matched.get("camera")
                meta.pop("label", None)
                if isinstance(matched_stem, str) and matched_stem:
                    robot_camera = meta.get("camera")
                    if (
                        isinstance(robot_camera, str)
                        and robot_camera
                        and robot_camera != matched_stem
                    ):
                        meta["robot_camera"] = robot_camera
                    meta["camera"] = matched_stem
                else:
                    meta.pop("camera", None)
                    meta.pop("robot_camera", None)
            label = _format_camera_label(meta, index)
            total_bytes += len(img_bytes)
            turn_images.append(
                TurnImage(
                    label=label,
                    data=img_bytes,
                    media_type=infer_image_media_type(img_bytes),
                )
            )
    return obs_state, turn_images, step_idx


class ObservationCollector:
    """Collect the latest environment observation and images without mutating state."""

    def __init__(
        self,
        toolkit: Toolkit,
        *,
        no_images: bool = False,
        max_images: int = 8,
        max_total_image_bytes: int = 16 * 1024 * 1024,
        policy_tools: StatelessCodePolicyTools | None = None,
    ) -> None:
        self._toolkit = toolkit
        self._no_images = no_images
        self._max_images = max_images
        self._max_total_image_bytes = max_total_image_bytes
        if policy_tools is not None:
            self._policy_tools: Any | None = policy_tools
        elif hasattr(toolkit, "has_underlying_tool") and hasattr(
            toolkit, "execute_host_tool"
        ):
            self._policy_tools = toolkit
        else:
            self._policy_tools = None

    def collect(self) -> ObservationSnapshot:
        """Read live observation via ``view_env_state`` or fall back to ``toolkit.state``."""
        try:
            env_state = self._toolkit.state
        except RuntimeError:
            env_state = None

        if self._policy_tools is not None and self._policy_tools.has_underlying_tool(
            "view_env_state"
        ):
            view_result = self._policy_tools.execute_host_tool("view_env_state", {})
            if not view_result.is_error:
                obs_state, turn_images, step_idx = extract_observation(
                    view_result,
                    no_images=self._no_images,
                    env_state=env_state,
                    max_images=self._max_images,
                    max_total_image_bytes=self._max_total_image_bytes,
                )
                text = json.dumps(
                    obs_state,
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                )
                return ObservationSnapshot(
                    state=obs_state,
                    text=text,
                    images=tuple(turn_images),
                    step_index=step_idx,
                )

        if env_state is None:
            return ObservationSnapshot(
                state=None,
                text="No environment state available.",
                images=(),
                step_index=None,
            )

        record = _latest_record(env_state)
        if record is None:
            return ObservationSnapshot(
                state=None,
                text="No observation steps recorded yet.",
                images=(),
                step_index=None,
            )

        obs_state = _strip_image_fields(record.to_blob())
        text = json.dumps(
            obs_state,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )

        images: list[TurnImage] = []
        if not self._no_images and self._max_images > 0:
            total_bytes = 0
            for name in sorted(record.artifacts):
                if len(images) >= self._max_images:
                    break
                if Path(name).suffix.lower() not in _IMAGE_SUFFIXES:
                    continue
                try:
                    raw = env_state.load_bytes(name, step=record.step_idx)
                except (FileNotFoundError, OSError):
                    continue
                if not raw:
                    continue
                if total_bytes + len(raw) > self._max_total_image_bytes:
                    continue
                total_bytes += len(raw)
                meta = {"camera": Path(name).stem}
                images.append(
                    TurnImage(
                        label=_format_camera_label(meta, len(images)),
                        data=raw,
                        media_type=infer_image_media_type(raw, fallback_name=name),
                    )
                )

        return ObservationSnapshot(
            state=obs_state,
            text=text,
            images=tuple(images),
            step_index=record.step_idx,
        )
