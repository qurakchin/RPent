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

"""Unit tests for stateless execution history storage and prompt rendering."""

from __future__ import annotations

from rpent.planner.stateless.history import CellRecord, HistoryStore


def test_render_empty_history_and_observation_defaults() -> None:
    store = HistoryStore()
    rendered = store.render_history_first_prompt(
        task_prompt="Pick up the red cube.",
        observation_summary="   ",
        current_turn=0,
        image_count=0,
    )

    assert "## Task\nPick up the red cube." in rendered
    assert "## Execution History" not in rendered
    assert "## Current Observation (Turn 0)\n(no observation recorded)" in rendered
    assert "Attached images:" not in rendered


def test_render_single_cell_with_outputs_error_and_bulky_result_stripping() -> None:
    store = HistoryStore()
    store.append_cell(
        CellRecord(
            turn=0,
            cell=1,
            namespace_epoch=0,
            code="res = robo.sense()\nprint(res['ok'])\n",
            stdout="True\n",
            stderr="minor warning\n",
            error="ValueError: bad joint angle",
            primitive_call_count=2,
            last_tool_result={
                "ok": True,
                "image": "base64-payload",
                "nested": {"images": ["a", "b"], "value": 3},
            },
            assistant_note="Checking joint state first.",
        )
    )

    rendered = store.render_history_first_prompt(
        task_prompt="Stack blocks.",
        observation_summary="step=1, gripper=open",
        current_turn=1,
        image_count=2,
    )

    assert "## Execution History" in rendered
    assert "### Turn 0 — Cell 1 (epoch=0, calls=2, status=error)" in rendered
    assert "```python\nres = robo.sense()\nprint(res['ok'])\n```" in rendered
    assert "**stdout:**\n```\nTrue\n```" in rendered
    assert "**stderr:**\n```\nminor warning\n```" in rendered
    assert "**error:** ValueError: bad joint angle" in rendered
    assert "**last_tool_result:**" in rendered
    assert "base64-payload" not in rendered
    assert '"images"' not in rendered
    assert '"value": 3' in rendered
    assert "**note:** Checking joint state first." in rendered
    assert "Attached images: 2 current camera view(s)." in rendered


def test_render_multiple_cells_notes_and_namespace_reset_annotation() -> None:
    store = HistoryStore()
    store.append_cell(
        CellRecord(
            turn=0,
            cell=1,
            namespace_epoch=0,
            code="x = 1",
            stdout="init",
            primitive_call_count=1,
        )
    )
    store.append_note(0, "   ")
    store.append_note(1, "Waiting before retry.")
    store.append_cell(
        CellRecord(
            turn=2,
            cell=2,
            namespace_epoch=0,
            code="while True: pass",
            error="TimeoutError: exceeded 5s",
            timed_out=True,
            interrupted=True,
            namespace_reset=True,
        )
    )
    store.append_cell(
        CellRecord(
            turn=3,
            cell=3,
            namespace_epoch=1,
            code="robo.finish(success=True)",
            primitive_call_count=1,
            finished=True,
        )
    )

    assert store.notes == [(1, "Waiting before retry.")]
    rendered = store.render_history_first_prompt(
        task_prompt="Complete the task.",
        observation_summary="step=3",
        current_turn=4,
    )

    idx_c1 = rendered.index("### Turn 0 — Cell 1 (epoch=0, calls=1, status=ok)")
    idx_note = rendered.index("### Turn 1 — Assistant Note\nWaiting before retry.")
    idx_c2 = rendered.index(
        "### Turn 2 — Cell 2 (epoch=0, calls=0, status=timed_out, namespace_reset)"
    )
    idx_reset_note = rendered.index(
        "_Note: Python namespace was reset after this cell; prior variables "
        "are no longer defined._"
    )
    idx_c3 = rendered.index("### Turn 3 — Cell 3 (epoch=1, calls=1, status=finished)")
    assert idx_c1 < idx_note < idx_c2 < idx_reset_note < idx_c3


def test_context_window_budget_compacts_then_drops_oldest_deterministically() -> None:
    store = HistoryStore()
    for turn in range(6):
        store.append_cell(
            CellRecord(
                turn=turn,
                cell=turn + 1,
                namespace_epoch=0,
                code=f"val_{turn} = '{'x' * 300}'",
                stdout=f"out_{turn}: " + ("y" * 300),
                primitive_call_count=turn,
            )
        )

    # First verify moderate budget compacts oldest entries but keeps latest cell intact.
    compacted_a = store.render_history_first_prompt(
        task_prompt="Keep moving carefully.",
        observation_summary="latest observation payload",
        current_turn=6,
        context_window=650,
    )
    compacted_b = store.render_history_first_prompt(
        task_prompt="Keep moving carefully.",
        observation_summary="latest observation payload",
        current_turn=6,
        context_window=650,
    )
    assert compacted_a == compacted_b
    assert "## Task\nKeep moving carefully." in compacted_a
    assert "## Current Observation (Turn 6)\nlatest observation payload" in compacted_a
    assert "[omitted for context budget]" in compacted_a
    assert "### Turn 5 — Cell 6 (epoch=0, calls=5, status=ok)" in compacted_a
    assert "val_5 = " in compacted_a

    # Very tight budget drops oldest compacted entries while still keeping Task,
    # Current Observation, and the most recent cell.
    dropped = store.render_history_first_prompt(
        task_prompt="Keep moving carefully.",
        observation_summary="latest observation payload",
        current_turn=6,
        context_window=100,
    )
    assert "## Task\nKeep moving carefully." in dropped
    assert "## Current Observation (Turn 6)\nlatest observation payload" in dropped
    assert "earlier history entries omitted for context budget" in dropped
    assert "### Turn 5 — Cell 6 (epoch=0, calls=5, status=ok)" in dropped
    assert "val_5 = " in dropped
    assert "Turn 0, Cell 1" not in dropped
