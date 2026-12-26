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

"""Offline unit tests for async session action-clip and episode video recording."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from rpent.session import EnvState
from rpent.session.video import ActionClipHandle, EpisodeVideoRecorder


class _FakeRecordingPrimitives:
    def __init__(self) -> None:
        self.started = False
        self.frames: list[np.ndarray] = []

    def start_recording(self) -> None:
        self.started = True
        self.frames = []

    def append_frame(self, value: int) -> None:
        self.frames.append(np.full((4, 4, 3), value, dtype=np.uint8))

    def recorded_frame_count(self) -> int:
        return len(self.frames)

    def frame_slice(self, start: int) -> list[np.ndarray]:
        return list(self.frames[start:])

    def stop_recording(self) -> list[np.ndarray]:
        frames = list(self.frames)
        self.started = False
        self.frames = []
        return frames


@pytest.mark.parametrize("bad_fps", [0, -5, True, 12.5])
def test_video_recorder_rejects_invalid_fps(bad_fps, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="fps must be a positive integer"):
        EpisodeVideoRecorder(
            _FakeRecordingPrimitives(), EnvState(tmp_path), fps=bad_fps
        )


def test_video_recorder_async_clips_and_episode_video(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    encoded_calls: list[tuple[Path, int, int, str]] = []

    def fake_mimwrite(dest: Path, frames: list[np.ndarray], *, fps: int, codec: str):
        assert os.environ.get("IMAGEIO_FFMPEG_NO_PREVENT_SIGINT") == "1"
        encoded_calls.append((Path(dest), len(frames), fps, codec))
        Path(dest).write_bytes(f"mp4:{len(frames)}".encode())

    monkeypatch.setattr("rpent.session.video.imageio.mimwrite", fake_mimwrite)
    primitives = _FakeRecordingPrimitives()
    state = EnvState(tmp_path)
    recorder = EpisodeVideoRecorder(primitives, state, fps=20)
    recorder.start()
    assert primitives.started

    # Disabled clip returns None and does not write.
    primitives.append_frame(1)
    frame_start = recorder.take_clip_start()
    assert (
        recorder.save_action_clip(
            frame_start=frame_start, action="reset", step_idx=0, enabled=False
        )
        is None
    )

    # Dropped step advances cursor.
    primitives.append_frame(99)
    recorder.take_clip_start()

    # Enabled clip returns ActionClipHandle immediately and writes under _dashboard_clips.
    primitives.append_frame(2)
    primitives.append_frame(3)
    frame_start = recorder.take_clip_start()
    handle = recorder.save_action_clip(
        frame_start=frame_start, action="move_to", step_idx=1, enabled=True
    )
    assert isinstance(handle, ActionClipHandle)
    expected_clip = tmp_path / "_dashboard_clips" / "step_01_move_to.mp4"
    assert handle.path == expected_clip
    assert handle.wait(timeout=5.0) == expected_clip
    assert expected_clip.read_bytes() == b"mp4:2"
    # Action clips must NOT be registered in states.json.
    assert not (tmp_path / "states.json").exists()

    # Empty slice returns None.
    frame_start = recorder.take_clip_start()
    assert (
        recorder.save_action_clip(
            frame_start=frame_start, action="render", step_idx=2, enabled=True
        )
        is None
    )

    # Episode video encodes asynchronously and registers in EnvState on drain().
    recorder.save_episode_video()
    assert state.exists("episode.mp4", step=None)
    assert state.load_bytes("episode.mp4", step=None) == b"mp4:4"
    assert not list(tmp_path.rglob(".*.tmp*"))
    recorder.close()  # idempotent


def test_video_recorder_supports_none_primitives_with_submit_episode_video(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_mimwrite(dest: Path, frames: list[np.ndarray], *, fps: int, codec: str):
        assert codec == "libx264"
        assert fps == 15
        Path(dest).write_bytes(f"frames:{len(frames)}".encode())

    monkeypatch.setattr("rpent.session.video.imageio.mimwrite", fake_mimwrite)
    state = EnvState(tmp_path)
    recorder = EpisodeVideoRecorder(None, state, fps=15)
    assert (
        recorder.save_action_clip(
            frame_start=0, action="move", step_idx=0, enabled=True
        )
        is None
    )
    recorder.submit_episode_video(
        [np.zeros((2, 2, 3), dtype=np.uint8) for _ in range(3)],
        name="episode.mp4",
    )
    recorder.drain()
    assert state.load_bytes("episode.mp4", step=None) == b"frames:3"
    assert not list(tmp_path.rglob(".*.tmp*"))


@pytest.mark.parametrize("failure_point", ["clip_slice", "clip_save", "stop", "save"])
def test_video_recorder_logs_warnings_without_aborting_on_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_point: str
) -> None:
    from rpent.session import video as video_mod

    frames = [np.zeros((2, 2, 3), dtype=np.uint8)]
    primitives = Mock(
        recorded_frame_count=Mock(return_value=1),
        frame_slice=Mock(return_value=frames),
        stop_recording=Mock(return_value=frames),
    )
    state = Mock(output_dir=tmp_path)
    logger = Mock()
    monkeypatch.setattr(video_mod, "logger", logger)

    if failure_point == "clip_slice":
        primitives.frame_slice.side_effect = RuntimeError("slice error")
    elif failure_point == "clip_save":

        def fail_clip(dest: Path, *_args, **_kwargs) -> None:
            Path(dest).write_bytes(b"partial")
            raise RuntimeError("clip encode error")

        monkeypatch.setattr(video_mod.imageio, "mimwrite", fail_clip)
    elif failure_point == "stop":
        primitives.stop_recording.side_effect = RuntimeError("stop error")
    else:

        def fail_episode(dest: Path, *_args, **_kwargs) -> None:
            Path(dest).write_bytes(b"partial")
            raise RuntimeError("episode encode error")

        monkeypatch.setattr(video_mod.imageio, "mimwrite", fail_episode)

    recorder = EpisodeVideoRecorder(primitives, state)
    if failure_point.startswith("clip"):
        handle = recorder.save_action_clip(
            frame_start=0, action="move_to", step_idx=3, enabled=True
        )
        if failure_point == "clip_slice":
            assert handle is None
        else:
            assert handle is not None
            assert handle.wait(timeout=5.0) is None
            assert handle.ready.is_set()
        recorder.close()
    else:
        recorder.save_episode_video()

    assert logger.warning.call_count == 1
    assert not list(tmp_path.rglob(".*.tmp*"))
