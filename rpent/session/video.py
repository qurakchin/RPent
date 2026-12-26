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

"""Session-scoped action-clip and episode video recording via ``EnvState``."""

from __future__ import annotations

import os
import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

import imageio.v2 as imageio

from rpent.utils.logging import get_logger

if TYPE_CHECKING:
    from rpent.session import EnvState

__all__ = [
    "ActionClipHandle",
    "EpisodeVideoRecorder",
    "FrameRecordingPrimitives",
]

logger = get_logger("episode_video")


class FrameRecordingPrimitives(Protocol):
    """Primitives surface that buffers per-step RGB frames for video export."""

    def start_recording(self) -> None:
        """Start buffering frames from subsequent environment steps."""

    def recorded_frame_count(self) -> int:
        """Return the number of frames currently buffered."""

    def frame_slice(self, start: int) -> list[Any]:
        """Return buffered frames recorded from ``start`` onward."""

    def stop_recording(self) -> list[Any]:
        """Stop buffering and return all recorded frames."""


@dataclass(frozen=True, slots=True)
class ActionClipHandle:
    """Handle for an action clip encoding asynchronously off the step path."""

    path: Path
    ready: threading.Event

    def wait(self, timeout: float = 15.0) -> Path | None:
        """Wait for encoding to finish and return ``path`` iff it exists as a file."""
        return (
            self.path
            if (self.ready.wait(timeout=timeout) and self.path.is_file())
            else None
        )


def _encode_mp4_atomic(destination: Path, frames: list[Any], *, fps: int) -> None:
    os.environ.setdefault("IMAGEIO_FFMPEG_NO_PREVENT_SIGINT", "1")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(
        f".{destination.stem}.{uuid4().hex}.tmp{destination.suffix}"
    )
    try:
        imageio.mimwrite(temporary, frames, fps=fps, codec="libx264")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


class EpisodeVideoRecorder:
    """Slice per-action Dashboard clips asynchronously and flush ``episode.mp4``."""

    def __init__(
        self,
        primitives: FrameRecordingPrimitives | None,
        state: EnvState,
        *,
        fps: int = 20,
    ) -> None:
        if isinstance(fps, bool) or not isinstance(fps, int) or fps <= 0:
            raise ValueError(f"fps must be a positive integer, got {fps!r}")
        self._primitives = primitives
        self._state = state
        self._fps = fps
        self._cursor = 0
        self._cond = threading.Condition()
        self._queue: deque[Callable[[], None]] = deque()
        self._completed_episodes: list[tuple[str, Path]] = []
        self._worker: threading.Thread | None = None
        self._closing = False

    def _enqueue(self, job: Callable[[], None]) -> None:
        with self._cond:
            self._queue.append(job)
            if self._worker is None or not self._worker.is_alive():
                self._closing = False
                self._worker = threading.Thread(
                    target=self._run,
                    name="rpent-video-encoder",
                    daemon=True,
                )
                self._worker.start()
            self._cond.notify_all()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._closing:
                    self._cond.wait()
                if not self._queue and self._closing:
                    return
                job = self._queue.popleft()
            job()

    def start(self) -> None:
        """Start buffering frames and reset the action-clip cursor."""
        if self._primitives is None:
            return
        self._primitives.start_recording()
        self._cursor = self._primitives.recorded_frame_count()

    def take_clip_start(self) -> int:
        """Advance the clip cursor to the current frame count and return the prior mark."""
        if self._primitives is None:
            return self._cursor
        frame_start = self._cursor
        self._cursor = self._primitives.recorded_frame_count()
        return frame_start

    def save_action_clip(
        self,
        *,
        frame_start: int,
        action: str,
        step_idx: int,
        enabled: bool,
    ) -> ActionClipHandle | None:
        """Asynchronously encode frames since ``frame_start`` outside ``EnvState``."""
        if not enabled or self._primitives is None:
            return None
        try:
            frames = self._primitives.frame_slice(frame_start)
            if not frames:
                return None
            frame_snapshot = list(frames)
            dest = (
                Path(self._state.output_dir)
                / "_dashboard_clips"
                / f"step_{step_idx:02d}_{action}.mp4"
            )
            ready = threading.Event()
        except Exception as exc:
            logger.warning(
                "failed to save action clip for step %s: %s",
                step_idx,
                exc,
            )
            return None

        def _encode_clip() -> None:
            try:
                _encode_mp4_atomic(dest, frame_snapshot, fps=self._fps)
            except Exception as exc:
                logger.warning(
                    "failed to save action clip for step %s: %s",
                    step_idx,
                    exc,
                )
            finally:
                ready.set()

        self._enqueue(_encode_clip)
        return ActionClipHandle(path=dest, ready=ready)

    def submit_episode_video(
        self,
        frames: Sequence[Any],
        *,
        name: str = "episode.mp4",
    ) -> None:
        """Asynchronously encode ``frames``; register in ``EnvState`` during ``drain()``."""
        frame_snapshot = list(frames)
        if not frame_snapshot:
            return
        episode_path = Path(name)
        temp_dest = (
            Path(self._state.output_dir)
            / f".{episode_path.stem}.{uuid4().hex}.episode.tmp{episode_path.suffix}"
        )

        def _encode_episode() -> None:
            try:
                _encode_mp4_atomic(temp_dest, frame_snapshot, fps=self._fps)
            except Exception as exc:
                temp_dest.unlink(missing_ok=True)
                logger.warning("failed to save episode video: %s", exc)
                return
            with self._cond:
                self._completed_episodes.append((name, temp_dest))

        self._enqueue(_encode_episode)

    def save_episode_video(self, name: str = "episode.mp4") -> None:
        """Stop recording, submit buffered frames for ``name``, and drain."""
        if self._primitives is not None:
            try:
                frames = self._primitives.stop_recording()
            except Exception as exc:
                logger.warning("failed to save episode video: %s", exc)
            else:
                if frames:
                    self.submit_episode_video(frames, name=name)
        self.drain()

    def drain(self) -> None:
        """Wait for queued encodings, join the worker, and register episode videos."""
        with self._cond:
            self._closing = True
            worker = self._worker
            self._cond.notify_all()
        if worker is not None and worker is not threading.current_thread():
            worker.join()
        with self._cond:
            self._worker = None
            completed = self._completed_episodes
            self._completed_episodes = []
        for name, temp_dest in completed:
            try:
                mp4_bytes = temp_dest.read_bytes()
                self._state.save(name, mp4_bytes, step=None)
            except Exception as exc:
                logger.warning("failed to save episode video: %s", exc)
            finally:
                temp_dest.unlink(missing_ok=True)

    def close(self) -> None:
        """Drain queued encodings and join the worker thread (idempotent)."""
        self.drain()
