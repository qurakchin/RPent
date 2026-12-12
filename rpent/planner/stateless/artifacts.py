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

"""Shared artifact writer and stop-info builder for stateless planners."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_MEDIA_EXT: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


_INCOMPLETE_DELIVERY_REASONS = frozenset(
    {
        "retry_wall_budget_exhausted",
        "host_error",
        "planner_error",
        "execution_state_unknown",
    }
)


def build_stop_info(
    *,
    reason: str,
    category: str | None = None,
    detail: str | None = None,
    execution_certain: bool = True,
    result_delivery_complete: bool | None = None,
    cleanup_complete: bool = True,
    allow_new_session: bool | None = None,
    process_interrupted: bool = False,
    error_preceded_cancel: bool = False,
) -> dict[str, Any]:
    """Build a uniform ``stop_info`` dictionary shared by API and Codex stateless runs."""
    if category is None:
        if reason in {"finish", "finish_requested", "native_task_success"}:
            category = "finish"
        elif reason in {"completed", "model_output"}:
            category = "completed"
        elif reason in {
            "tool_limit",
            "max_turns",
            "token_window_exceeded",
            "act_call_limit",
            "budget",
            "request_limit",
            "response_truncated",
            "environment_terminal",
            "step_budget",
            "cell_budget",
        }:
            category = "budget"
        elif reason in {"timeout", "wall_budget_exhausted"}:
            category = "timeout"
        elif reason in {"cancelled", "interrupted"}:
            category = "cancelled"
        elif reason == "retry_wall_budget_exhausted":
            category = "error"
        else:
            category = "error"

    effective_process_interrupted = bool(process_interrupted)
    if effective_process_interrupted:
        effective_delivery_complete = False
    elif result_delivery_complete is None:
        effective_delivery_complete = not (
            category == "error" or reason in _INCOMPLETE_DELIVERY_REASONS
        )
    else:
        effective_delivery_complete = bool(result_delivery_complete)

    effective_execution_certain = (
        False if reason == "execution_state_unknown" else bool(execution_certain)
    )
    effective_cleanup_complete = bool(cleanup_complete)

    if allow_new_session is None:
        effective_allow_new_session = False
    else:
        effective_allow_new_session = bool(allow_new_session)

    info: dict[str, Any] = {
        "reason": reason,
        "category": category,
        "detail": detail,
        "execution_certain": effective_execution_certain,
        "result_delivery_complete": effective_delivery_complete,
        "cleanup_complete": effective_cleanup_complete,
        "allow_new_session": effective_allow_new_session,
        "process_interrupted": effective_process_interrupted,
    }
    if error_preceded_cancel:
        info["error_preceded_cancel"] = True
    return info


class StatelessArtifacts:
    """Persist uniform stateless run artifacts under ``<output_dir>/stateless/``.

    Files written (when ``output_dir`` is provided):
    - ``stateless/system_prompt.txt``
    - ``stateless/input-images/turn_NNNN_II_<label>.<ext>``
    - ``stateless/submissions/turn_NNNN.{py,json}``
    - ``stateless/turn_NNNN.json``
    - ``stateless/report.json``
    """

    def __init__(self, output_dir: Path | None) -> None:
        self._root: Path | None = (
            (Path(output_dir) / "stateless") if output_dir is not None else None
        )

    @property
    def root(self) -> Path | None:
        return self._root

    def _ensure_dir(self, subdir: str | None = None) -> Path | None:
        if self._root is None:
            return None
        target = self._root / subdir if subdir else self._root
        target.mkdir(parents=True, exist_ok=True)
        return target

    def save_system_prompt(self, text: str) -> Path | None:
        base = self._ensure_dir()
        if base is None:
            return None
        path = base / "system_prompt.txt"
        path.write_text(text, encoding="utf-8")
        return path

    def save_input_images(self, turn: int, images: Sequence[Any]) -> list[Path]:
        if not images:
            return []
        img_dir = self._ensure_dir("input-images")
        if img_dir is None:
            return []
        written: list[Path] = []
        for idx, img in enumerate(images):
            media_type = str(getattr(img, "media_type", "image/png") or "image/png")
            ext = _MEDIA_EXT.get(media_type.lower(), ".png")
            raw_label = str(getattr(img, "label", "") or f"image_{idx}")
            safe_label = (
                re.sub(r"[^A-Za-z0-9._-]+", "_", raw_label).strip("_")[:48].strip("_")
                or "image"
            )
            img_bytes = img.data if hasattr(img, "data") else img.image_bytes
            path = img_dir / f"turn_{turn:04d}_{idx:02d}_{safe_label}{ext}"
            path.write_bytes(img_bytes)
            written.append(path)
        return written

    def save_submission(
        self,
        *,
        turn: int,
        code: str,
        arguments: Mapping[str, Any],
        cell_id: str | None = None,
        tool_call_id: str | None = None,
        receipt: Mapping[str, Any] | None = None,
    ) -> Path | None:
        sub_dir = self._ensure_dir("submissions")
        if sub_dir is None:
            return None
        (sub_dir / f"turn_{turn:04d}.py").write_text(code, encoding="utf-8")
        payload_receipt = dict(receipt) if receipt is not None else {}
        payload_receipt.setdefault("accepted", True)
        payload_receipt.setdefault("planner_turn", turn)
        if cell_id is not None:
            payload_receipt.setdefault("cell_id", cell_id)
        if tool_call_id is not None:
            payload_receipt.setdefault("tool_call_id", tool_call_id)
        payload_receipt.setdefault("motion_attempted", False)
        meta_path = sub_dir / f"turn_{turn:04d}.json"
        meta_path.write_text(
            json.dumps(
                {"arguments": dict(arguments), "receipt": payload_receipt},
                ensure_ascii=False,
                indent=2,
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )
        return meta_path

    def save_turn(self, turn: int, payload: Mapping[str, Any]) -> Path | None:
        base = self._ensure_dir()
        if base is None:
            return None
        path = base / f"turn_{turn:04d}.json"
        path.write_text(
            json.dumps(dict(payload), ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        return path

    def save_report(self, payload: Mapping[str, Any]) -> Path | None:
        base = self._ensure_dir()
        if base is None:
            return None
        path = base / "report.json"
        path.write_text(
            json.dumps(dict(payload), ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        return path
