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

"""Unit tests for read-only stateless observation collection."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any

from rpent.planner.stateless.observation import ObservationCollector


class _RaisingToolkit:
    @property
    def state(self) -> Any:
        raise RuntimeError("state not initialized")


class _StubToolkit:
    def __init__(self, state: Any) -> None:
        self._state = state

    @property
    def state(self) -> Any:
        return self._state


@dataclass
class _FakeRecord:
    step_idx: int
    blob: dict[str, Any]
    artifacts: set[str] = field(default_factory=set)

    def to_blob(self) -> dict[str, Any]:
        return self.blob


class _FakeState:
    def __init__(
        self,
        record: _FakeRecord | None,
        files: dict[str, bytes] | None = None,
    ) -> None:
        self._record = record
        self._files = dict(files or {})
        self.write_calls: list[str] = []

    def latest_record(self) -> _FakeRecord | None:
        return self._record

    def load_bytes(self, name: str, *, step: int | None = -1) -> bytes:
        del step
        if name not in self._files:
            raise FileNotFoundError(name)
        return self._files[name]

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.write_calls.append("save")
        raise AssertionError("ObservationCollector must not mutate state")


class _GetOnlyEmptyState:
    def get(self, idx: int) -> Any:
        raise LookupError(f"no step {idx}")


def test_collect_when_toolkit_state_raises_or_is_missing() -> None:
    snap_err = ObservationCollector(
        _RaisingToolkit()  # type: ignore[arg-type]
    ).collect()
    assert snap_err.summary == "No environment state available."
    assert snap_err.images == ()
    assert snap_err.step_idx is None

    snap_none = ObservationCollector(
        _StubToolkit(None)  # type: ignore[arg-type]
    ).collect()
    assert snap_none.summary == "No environment state available."
    assert snap_none.images == ()
    assert snap_none.step_idx is None


def test_collect_when_no_record_available() -> None:
    snap_empty = ObservationCollector(
        _StubToolkit(_FakeState(None))  # type: ignore[arg-type]
    ).collect()
    assert snap_empty.summary == "No observation steps recorded yet."
    assert snap_empty.images == ()
    assert snap_empty.step_idx is None

    snap_lookup = ObservationCollector(
        _StubToolkit(_GetOnlyEmptyState())  # type: ignore[arg-type]
    ).collect()
    assert snap_lookup.summary == "No observation steps recorded yet."
    assert snap_lookup.images == ()
    assert snap_lookup.step_idx is None


def test_collect_record_with_images_and_readonly_behavior() -> None:
    original_blob = {
        "step_idx": 4,
        "state": {"ee_pos": [0.1, 0.2, 0.3], "image": "raw-blob"},
        "images": ["ignored"],
        "artifacts": ["cam_b.jpg", "cam_a.png", "meta.json", "missing.png"],
    }
    record = _FakeRecord(
        step_idx=4,
        blob=copy.deepcopy(original_blob),
        artifacts={"cam_b.jpg", "cam_a.png", "meta.json", "missing.png"},
    )
    state = _FakeState(
        record,
        files={
            "cam_a.png": b"png-bytes",
            "cam_b.jpg": b"jpg-bytes",
            "meta.json": b"{}",
        },
    )
    collector = ObservationCollector(_StubToolkit(state))  # type: ignore[arg-type]

    snapshot = collector.collect()

    assert snapshot.step_idx == 4
    parsed = json.loads(snapshot.summary)
    assert parsed["state"] == {"ee_pos": [0.1, 0.2, 0.3]}
    assert "images" not in parsed
    assert len(snapshot.images) == 2
    assert snapshot.images[0].label == "Current camera: cam_a"
    assert snapshot.images[0].image_bytes == b"png-bytes"
    assert snapshot.images[0].media_type == "image/png"
    assert snapshot.images[1].label == "Current camera: cam_b"
    assert snapshot.images[1].image_bytes == b"jpg-bytes"
    assert snapshot.images[1].media_type == "image/jpeg"

    # Read-only guarantee: record and state were not mutated.
    assert record.blob == original_blob
    assert record.artifacts == {"cam_b.jpg", "cam_a.png", "meta.json", "missing.png"}
    assert state.write_calls == []


def test_collect_respects_no_images_max_images_and_max_total_bytes() -> None:
    record = _FakeRecord(
        step_idx=2,
        blob={"step_idx": 2, "state": {"ok": True}},
        artifacts={"01_front.png", "02_wrist.jpeg", "03_side.png"},
    )
    state = _FakeState(
        record,
        files={
            "01_front.png": b"a" * 6,
            "02_wrist.jpeg": b"b" * 10,
            "03_side.png": b"c" * 4,
        },
    )
    toolkit = _StubToolkit(state)

    snap_no_img = ObservationCollector(
        toolkit,  # type: ignore[arg-type]
        no_images=True,
    ).collect()
    assert snap_no_img.step_idx == 2
    assert snap_no_img.images == ()

    snap_max_img = ObservationCollector(
        toolkit,  # type: ignore[arg-type]
        max_images=2,
    ).collect()
    assert [img.label for img in snap_max_img.images] == [
        "Current camera: 01_front",
        "Current camera: 02_wrist",
    ]
    assert snap_max_img.images[1].media_type == "image/jpeg"

    # Budget of 10 bytes fits 01_front (6B), skips 02_wrist (10B), fits 03_side (4B).
    snap_max_bytes = ObservationCollector(
        toolkit,  # type: ignore[arg-type]
        max_total_image_bytes=10,
    ).collect()
    assert [img.label for img in snap_max_bytes.images] == [
        "Current camera: 01_front",
        "Current camera: 03_side",
    ]
    assert sum(len(img.image_bytes) for img in snap_max_bytes.images) == 10
