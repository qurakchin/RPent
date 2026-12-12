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
from dataclasses import dataclass, field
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
    meta: dict[str, Any] = field(default_factory=dict)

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
    is_error: bool = False
    error: str | None = None
    native_finish: dict[str, Any] | None = None
    execution_uncertain: bool = False
    native_stop_reason: str | None = None
    cancelled: bool = False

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


def _format_camera_label(
    meta: Mapping[str, Any],
    index: int,
    *,
    include_pixel_source: bool = False,
) -> str:
    custom_label = meta.get("label")
    if isinstance(custom_label, str) and custom_label.strip():
        base = custom_label
    else:
        camera = str(meta.get("camera") or f"camera_{index}")
        robot_camera = meta.get("robot_camera")
        display_camera = (
            f"{camera} ({robot_camera})"
            if isinstance(robot_camera, str) and robot_camera and robot_camera != camera
            else camera
        )
        base = f"Current camera: {display_camera}"
    if not include_pixel_source:
        return base
    parts: list[str] = []
    obs_id = meta.get("observation_id")
    if obs_id is not None and str(obs_id).strip():
        parts.append(f"observation_id={obs_id}")
    width = meta.get("image_width")
    if width is None:
        width = meta.get("width")
    height = meta.get("image_height")
    if height is None:
        height = meta.get("height")
    if width is not None:
        parts.append(f"image_width={width}")
    if height is not None:
        parts.append(f"image_height={height}")
    parts.append("pixel_xy=[column,row]")
    return f"{base} ({', '.join(parts)})"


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
    include_pixel_source: bool = False,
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
            top_obs_id = data.get("observation_id")
            if (
                top_obs_id is not None
                and "observation_id" not in meta
                and str(top_obs_id).strip()
            ):
                meta["observation_id"] = top_obs_id
            if byte_matched:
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
            label = _format_camera_label(
                meta, index, include_pixel_source=include_pixel_source
            )
            total_bytes += len(img_bytes)
            turn_images.append(
                TurnImage(
                    label=label,
                    data=img_bytes,
                    media_type=infer_image_media_type(img_bytes),
                    meta=meta,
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
        include_pixel_source: bool = False,
    ) -> None:
        self._toolkit = toolkit
        self._no_images = no_images
        self._max_images = max_images
        self._max_total_image_bytes = max_total_image_bytes
        self._include_pixel_source = include_pixel_source
        if policy_tools is not None:
            self._policy_tools: Any | None = policy_tools
        elif hasattr(toolkit, "has_underlying_tool") and hasattr(
            toolkit, "execute_host_tool"
        ):
            self._policy_tools = toolkit
        else:
            self._policy_tools = None

    def collect(self) -> ObservationSnapshot:
        """Read live observation via ``observe`` / ``view_env_state`` or fall back to ``toolkit.state``."""
        try:
            env_state = self._toolkit.state
        except RuntimeError:
            env_state = None

        obs_tool: str | None = None
        if self._policy_tools is not None:
            if self._policy_tools.has_underlying_tool("observe"):
                obs_tool = "observe"
            elif self._policy_tools.has_underlying_tool("view_env_state"):
                obs_tool = "view_env_state"

        fallback_uncertain = bool(
            getattr(self._policy_tools, "execution_uncertain", False)
        )
        if obs_tool is not None:
            obs_result = self._policy_tools.execute_host_tool(obs_tool, {})
            uncertain = bool(
                getattr(obs_result, "execution_uncertain", False) or fallback_uncertain
            )
            is_cancelled = isinstance(obs_result.data, Mapping) and (
                obs_result.data.get("code") == "tool_cancelled"
                or (
                    obs_result.data.get("interrupted") is True
                    and obs_result.data.get("code") in {"tool_cancelled", "cancelled"}
                )
            )
            if is_cancelled:
                raw_error = getattr(obs_result, "error", None)
                if raw_error is None and isinstance(obs_result.data, Mapping):
                    raw_error = obs_result.data.get("error")
                error_msg = str(raw_error or "observation cancelled")
                return ObservationSnapshot(
                    state={},
                    text=error_msg,
                    images=(),
                    step_index=None,
                    is_error=False,
                    error=error_msg,
                    execution_uncertain=uncertain,
                    cancelled=True,
                )
            if obs_result.is_error:
                if (
                    obs_tool == "view_env_state"
                    and env_state is not None
                    and _latest_record(env_state) is not None
                ):
                    fallback_uncertain = uncertain
                else:
                    raw_error = getattr(obs_result, "error", None)
                    if raw_error is None and isinstance(obs_result.data, Mapping):
                        raw_error = obs_result.data.get("error")
                    error_msg = str(raw_error or "observation failed")
                    return ObservationSnapshot(
                        state={},
                        text=error_msg,
                        images=(),
                        step_index=None,
                        is_error=True,
                        error=error_msg,
                        execution_uncertain=uncertain,
                    )
            else:
                native_finish: dict[str, Any] | None = None
                native_stop_reason: str | None = None
                if (
                    obs_tool == "observe"
                    and isinstance(obs_result.data, Mapping)
                    and obs_result.data.get("_finish") is True
                ):
                    native_finish = dict(obs_result.data)
                    raw_stop_reason = obs_result.data.get("stop_reason")
                    native_stop_reason = (
                        raw_stop_reason
                        if isinstance(raw_stop_reason, str) and raw_stop_reason
                        else "native_task_success"
                    )
                obs_state, turn_images, step_idx = extract_observation(
                    obs_result,
                    no_images=self._no_images,
                    env_state=None if obs_tool == "observe" else env_state,
                    max_images=self._max_images,
                    max_total_image_bytes=self._max_total_image_bytes,
                    include_pixel_source=self._include_pixel_source,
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
                    native_finish=native_finish,
                    execution_uncertain=uncertain,
                    native_stop_reason=native_stop_reason,
                )

        if env_state is None:
            return ObservationSnapshot(
                state=None,
                text="No environment state available.",
                images=(),
                step_index=None,
                execution_uncertain=fallback_uncertain,
            )

        record = _latest_record(env_state)
        if record is None:
            return ObservationSnapshot(
                state=None,
                text="No observation steps recorded yet.",
                images=(),
                step_index=None,
                execution_uncertain=fallback_uncertain,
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
                        label=_format_camera_label(
                            meta,
                            len(images),
                            include_pixel_source=self._include_pixel_source,
                        ),
                        data=raw,
                        media_type=infer_image_media_type(raw, fallback_name=name),
                        meta=meta,
                    )
                )

        return ObservationSnapshot(
            state=obs_state,
            text=text,
            images=tuple(images),
            step_index=record.step_idx,
            execution_uncertain=fallback_uncertain,
        )
