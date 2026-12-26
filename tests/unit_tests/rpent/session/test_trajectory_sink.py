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

"""Offline unit tests for bounded background trajectory artifact writes."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import numpy as np
import pytest

from rpent.session import EnvState, Payload
from rpent.session.trajectory_sink import TrajectorySink


def test_sink_writes_snapshots_atomically_for_npy_and_bin(tmp_path: Path) -> None:
    sink = TrajectorySink()
    array = np.arange(12, dtype=np.int32).reshape(3, 4)
    npy_dest = tmp_path / "artifacts" / "arr.npy"
    bin_dest = tmp_path / "artifacts" / "raw.bin"

    sink.enqueue(npy_dest, array)
    sink.enqueue(bin_dest, b"payload-bytes")
    # Mutate caller array after enqueue; snapshot must preserve original data.
    array[:] = -1

    assert sink.wait(npy_dest) is None
    assert sink.wait(bin_dest) is None
    sink.close()
    sink.close()  # idempotent

    expected = np.arange(12, dtype=np.int32).reshape(3, 4)
    np.testing.assert_array_equal(np.load(npy_dest, allow_pickle=False), expected)
    assert bin_dest.read_bytes() == b"payload-bytes"
    assert not list(tmp_path.rglob(".*.tmp*"))


def test_sink_backpressure_falls_back_to_sync_write(tmp_path: Path) -> None:
    sink = TrajectorySink(max_bytes=8)
    big_bytes = b"0123456789abcdef"
    dest = tmp_path / "artifacts" / "big.bin"

    sink.enqueue(dest, big_bytes)
    # Sync fallback completes before enqueue returns.
    assert dest.read_bytes() == big_bytes
    assert sink.wait(dest) is None
    sink.close()


def test_sink_records_failure_in_ledger_and_unblocks_waiters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    release = threading.Event()
    dest = tmp_path / "artifacts" / "bad.bin"

    def fail_write(path: Path, value: np.ndarray | bytes) -> None:
        del path, value
        started.set()
        assert release.wait(5)
        raise OSError("disk full")

    monkeypatch.setattr(
        "rpent.session.trajectory_sink._write_atomic",
        fail_write,
    )
    sink = TrajectorySink()
    sink.enqueue(dest, b"data")
    assert started.wait(5)
    release.set()

    error = sink.wait(dest)
    assert error is not None
    assert "OSError: disk full" in error
    sink.wait_all()
    sink.close()


def test_sink_rejects_invalid_max_bytes_and_payload_type(tmp_path: Path) -> None:
    for bad in (0, -1, True):
        with pytest.raises(ValueError, match="max_bytes"):
            TrajectorySink(max_bytes=bad)
    sink = TrajectorySink()
    with pytest.raises(TypeError, match="numpy arrays or bytes"):
        sink.enqueue(tmp_path / "x.bin", "not-bytes")  # type: ignore[arg-type]
    sink.close()


def test_env_state_marks_failed_async_trajectory_artifact_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = EnvState(tmp_path)
    state.start_task(
        instruction="test",
        config=Payload(
            format="rpent.task_config",
            format_version="1",
            data={},
            completeness="complete",
        ),
    )

    def fail_write(path: Path, value: np.ndarray | bytes) -> None:
        del value
        if path.name == "fail.npy":
            raise OSError("no space left")
        path.parent.mkdir(parents=True, exist_ok=True)
        np.save(path, np.array([1, 2, 3]), allow_pickle=False)

    monkeypatch.setattr(
        "rpent.session.trajectory_sink._write_atomic",
        fail_write,
    )
    bad_ref = state.save_trajectory_artifact(
        np.array([4, 5, 6], dtype=np.int32), name="fail.npy"
    )
    state.register_observation(
        payload=Payload(
            format="rpent.obs",
            format_version="1",
            data={"frame": bad_ref},
            completeness="complete",
        )
    )
    obs_id = next(iter(state._observations))
    tool_id = state.register_tool_call(
        planner_id=None,
        name="move",
        arguments=Payload(
            format="rpent.args",
            format_version="1",
            data={"array": bad_ref},
            completeness="complete",
        ),
    )
    state.register_action(
        tool_call_id=tool_id,
        source="direct",
        action=Payload(
            format="rpent.action",
            format_version="1",
            data={"x": 1},
            completeness="complete",
        ),
        before_observation_id=obs_id,
        after_observation_id=None,
    )
    state.end_task(status="completed", stop_reason="done")

    root = state.save_planner_trajectory()
    state.close_trajectory_sink()
    state.close_trajectory_sink()  # idempotent

    action_row = json.loads((root / "actions.jsonl").read_text().strip())
    obs_payload = action_row["before_observation"]["payload"]
    assert obs_payload["completeness"] == "partial"
    assert obs_payload["data"]["frame"] is None
    assert obs_payload["missing"]["/frame"]["reason"] == "capture_failed"
    assert "OSError: no space left" in obs_payload["missing"]["/frame"]["detail"]


def test_save_planner_trajectory_handles_duplicate_failing_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = EnvState(tmp_path)
    state.start_task(
        instruction="dup_fail",
        config=Payload(
            format="rpent.task_config",
            format_version="1",
            data={},
            completeness="complete",
        ),
    )

    def fail_write(path: Path, value: np.ndarray | bytes) -> None:
        if path.suffix == ".bin":
            raise OSError("disk full")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"ok")

    monkeypatch.setattr("rpent.session.trajectory_sink._write_atomic", fail_write)
    blob = b"identical-failing-bytes"
    state.register_observation(
        payload=Payload(
            format="rpent.obs",
            format_version="1",
            data={"first": blob, "second": blob},
            completeness="complete",
        )
    )
    obs_id = next(iter(state._observations))
    tool_id = state.register_tool_call(
        planner_id=None,
        name="noop",
        arguments=Payload(
            format="rpent.args",
            format_version="1",
            data={},
            completeness="complete",
        ),
    )
    state.register_action(
        tool_call_id=tool_id,
        source="direct",
        action=Payload(
            format="rpent.action",
            format_version="1",
            data={},
            completeness="complete",
        ),
        before_observation_id=obs_id,
        after_observation_id=None,
    )
    state.end_task(status="completed", stop_reason="done")

    root = state.save_planner_trajectory()
    state.close_trajectory_sink()

    action_row = json.loads((root / "actions.jsonl").read_text().strip())
    obs_payload = action_row["before_observation"]["payload"]
    assert obs_payload["completeness"] == "partial"
    assert obs_payload["data"]["first"] is None
    assert obs_payload["data"]["second"] is None
    assert obs_payload["missing"]["/first"]["reason"] == "capture_failed"
    assert obs_payload["missing"]["/second"]["reason"] == "capture_failed"
