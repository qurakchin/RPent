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

"""Unit tests for context types, sanitization, conversation history, loader, and request validation."""

from __future__ import annotations

import json
import math
from types import MappingProxyType

import numpy as np
import pytest

import rpent.planner.context as context_pkg
from rpent.planner.context.history import ConversationHistory
from rpent.planner.context.prefix_compaction import PrefixCompactionStrategy
from rpent.planner.context.reconstructed_history import ReconstructedHistoryStrategy
from rpent.planner.context.strategy import (
    BUILTIN_CONTEXT_STRATEGIES,
    BaseContextStrategy,
    Request,
    TokenBudget,
    TurnContext,
    estimate_request_tokens,
    load_strategy,
    validate_request,
)
from rpent.planner.context.types import (
    IMAGE_TOKEN_ESTIMATE,
    ImagePart,
    InputTokenBudgetExceeded,
    InvalidRequestError,
    Item,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolResultPart,
    dump_json_strict,
    estimate_tokens,
    infer_image_media_type,
    sanitize_json_value,
)

_PNG_HEADER = b"\x89PNG\r\n\x1a\npayload"
_JPEG_HEADER = b"\xff\xd8\xff\xe0payload"


def _req(*items: Item, system: str = "sys") -> Request:
    return Request(system=system, items=items)


def test_sanitize_and_dump_json_strict_handles_special_types() -> None:
    small = np.array([1, 2, 3], dtype=np.int32)
    large = np.zeros((10, 10), dtype=np.float32)
    payload = {
        "nan": float("nan"),
        "inf": math.inf,
        "bytes": b"abc",
        "set": {2, 1},
        "small": small,
        "large": large,
        "images": ["should_strip"],
    }
    cleaned = sanitize_json_value(payload, strip_keys=frozenset({"images"}))
    assert "images" not in cleaned
    assert cleaned["nan"] == "nan"
    assert cleaned["inf"] == "inf"
    assert cleaned["bytes"] == "<bytes len=3>"
    assert cleaned["set"] == [1, 2]
    assert cleaned["small"] == [1, 2, 3]
    assert cleaned["large"] == "<ndarray shape=(10, 10) dtype=float32>"
    parsed = json.loads(dump_json_strict(cleaned))
    assert parsed["small"] == [1, 2, 3]


def test_infer_image_media_type_and_estimate_tokens() -> None:
    assert infer_image_media_type(_PNG_HEADER) == "image/png"
    assert infer_image_media_type(_JPEG_HEADER) == "image/jpeg"
    assert infer_image_media_type(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
    assert infer_image_media_type(b"unknown", fallback_name="a.jpg") == "image/jpeg"
    assert ImagePart(data=_JPEG_HEADER).media_type == "image/jpeg"

    assert estimate_tokens("abcdef", image_count=2) == 2 + 2 * IMAGE_TOKEN_ESTIMATE
    req = _req(
        Item(role="user", parts=(TextPart("hello world"), ImagePart(data=_PNG_HEADER))),
        system="system",
    )
    assert estimate_request_tokens(req) == (
        (len(b"system") + len(b"hello world")) // 3 + IMAGE_TOKEN_ESTIMATE
    )


def test_conversation_history_tracks_cells_notes_turns_and_act_range() -> None:
    history = ConversationHistory(system_prompt="sys")
    r1 = history.append_cell(
        cell_id=1,
        turn=1,
        code="robo.a()",
        calls=({"tool": "a"}, {"tool": "b"}),
    )
    history.append_note(2, "  thinking  ")
    history.append_note(2, "   ")
    r2 = history.append_cell(
        cell_id=2,
        turn=3,
        code="robo.c()",
        calls=({"tool": "c"},),
    )

    assert r1 == (0, 2)
    assert r2 == (2, 3)
    assert history.cell_count == 2
    assert history.total_act_calls == 3
    assert [item.role for item in history.items] == [
        "assistant",
        "tool",
        "assistant",
        "assistant",
        "tool",
    ]
    assert [item.turn for item in history.items] == [1, 1, 2, 3, 3]
    assert history.items[2].parts == (TextPart("thinking"),)
    assert history.items[1].parts[0].content["cell"]["act_range"] == [0, 2]  # type: ignore[union-attr]
    assert history.items[4].parts[0].content["cell"]["act_range"] == [2, 3]  # type: ignore[union-attr]


def test_load_strategy_builtins_and_errors() -> None:
    assert BUILTIN_CONTEXT_STRATEGIES == (
        "default",
        "reconstructed_history",
        "prefix_compaction",
    )
    assert load_strategy("default") is None
    assert load_strategy(" default ") is None
    loaded = load_strategy("reconstructed_history")
    assert isinstance(loaded, ReconstructedHistoryStrategy)
    compacting = load_strategy("prefix_compaction")
    assert isinstance(compacting, PrefixCompactionStrategy)
    with pytest.raises(ValueError, match="non-empty"):
        load_strategy("   ")
    with pytest.raises(ValueError, match="Unsupported context strategy"):
        load_strategy("unknown_strategy")


def test_token_budget_and_turn_context_invariants() -> None:
    assert TokenBudget(window=100).window == 100
    for bad_window in (True, False, 0, -1):
        with pytest.raises(ValueError, match="positive integer"):
            TokenBudget(window=bad_window)  # type: ignore[arg-type]

    nested: dict[str, object] = {"a": [1, 2]}
    item = Item(role="user", parts=(TextPart("hi"),), turn=1)
    ctx_none = TurnContext(
        turn=1,
        system_prompt="sys",
        items=[item],  # type: ignore[arg-type]
        tools=None,
        memo=nested,
    )
    assert isinstance(ctx_none.items, tuple) and ctx_none.items == (item,)
    assert ctx_none.tools is None
    assert isinstance(ctx_none.memo, MappingProxyType)
    nested["a"] = [99]
    assert ctx_none.memo["a"] == [1, 2]
    with pytest.raises(TypeError):
        ctx_none.memo["b"] = 3  # type: ignore[index]

    ctx_empty = TurnContext(turn=1, system_prompt="sys", tools=())
    assert ctx_empty.tools == ()
    ctx_list_tools = TurnContext(
        turn=1,
        system_prompt="sys",
        tools=[{"type": "function"}],  # type: ignore[arg-type]
    )
    assert ctx_list_tools.tools == ({"type": "function"},)


def test_context_package_drops_removed_legacy_exports() -> None:
    for removed in (
        "BaseCompactionStrategy",
        "compact_request",
        "HistoryStore",
        "MessageContext",
        "require_strategy_context",
    ):
        assert not hasattr(context_pkg, removed), removed


def test_validate_request_accepts_valid_multi_turn_and_enforces_invariants() -> None:
    valid = _req(
        Item(role="user", parts=(TextPart("go"), ImagePart(data=_PNG_HEADER))),
        Item(role="assistant", parts=(TextPart("working"),)),
        Item(role="user", parts=(TextPart("next"),)),
    )
    assert validate_request(valid) > 0

    with pytest.raises(InputTokenBudgetExceeded):
        validate_request(valid, max_input_tokens=10)

    invalid_cases = [
        _req(),
        _req(Item(role="system", parts=(TextPart("no"),))),  # type: ignore[arg-type]
        _req(Item(role="tool", parts=(TextPart("no tool role"),))),
        _req(Item(role="user", parts=())),
        _req(Item(role="user", parts=(TextPart(""),))),
        _req(Item(role="user", parts=(ImagePart(data=b""),))),
        _req(Item(role="assistant", parts=(ImagePart(data=_PNG_HEADER),))),
        _req(Item(role="user", parts=(ToolCallPart("c1", "python", {}),))),
        _req(Item(role="assistant", parts=(TextPart("ending on assistant"),))),
    ]
    for bad in invalid_cases:
        with pytest.raises(InvalidRequestError):
            validate_request(bad)


def test_validate_request_supports_tool_call_and_thinking_pairing() -> None:
    single_turn = _req(
        Item(role="user", parts=(TextPart("look around"),)),
        Item(
            role="assistant",
            parts=(
                ThinkingPart("Need a top view first."),
                ToolCallPart("c1", "view_env", {"camera": "top"}),
            ),
        ),
        Item(
            role="tool",
            parts=(
                ToolResultPart("c1", "view_env", {"step": 1}),
                ImagePart(data=_PNG_HEADER, label="top"),
            ),
        ),
    )
    tokens = validate_request(single_turn)
    assert tokens > IMAGE_TOKEN_ESTIMATE
    assert estimate_request_tokens(single_turn) == tokens

    parallel_separate = _req(
        Item(role="user", parts=(TextPart("inspect"),)),
        Item(
            role="assistant",
            parts=(
                ToolCallPart("c1", "segment", {"camera": "top"}),
                ToolCallPart("c2", "segment", {"camera": "wrist"}),
            ),
        ),
        Item(role="tool", parts=(ToolResultPart("c1", "segment", {"mask_id": "m1"}),)),
        Item(role="tool", parts=(ToolResultPart("c2", "segment", {"mask_id": "m2"}),)),
    )
    assert validate_request(parallel_separate) > 0

    parallel_batched_then_user = _req(
        Item(role="user", parts=(TextPart("inspect"),)),
        Item(
            role="assistant",
            parts=(
                ToolCallPart("c1", "segment", {}),
                ToolCallPart("c2", "view_env", {}),
            ),
        ),
        Item(
            role="tool",
            parts=(
                ToolResultPart("c1", "segment", "bad args", is_error=True),
                ToolResultPart("c2", "view_env", '{"step": 0}'),
            ),
        ),
        Item(role="user", parts=(TextPart("try again"),)),
    )
    assert validate_request(parallel_batched_then_user) > 0


def test_validate_request_rejects_broken_tool_pairing_and_invalid_parts() -> None:
    invalid_cases = [
        # Orphan tool result without preceding assistant ToolCallPart
        _req(
            Item(role="user", parts=(TextPart("hi"),)),
            Item(role="tool", parts=(ToolResultPart("c1", "view_env", "{}"),)),
        ),
        # Mismatched call_id
        _req(
            Item(role="user", parts=(TextPart("hi"),)),
            Item(role="assistant", parts=(ToolCallPart("c1", "view_env", {}),)),
            Item(role="tool", parts=(ToolResultPart("c2", "view_env", "{}"),)),
        ),
        # Matching call_id with mismatched tool name
        _req(
            Item(role="user", parts=(TextPart("hi"),)),
            Item(role="assistant", parts=(ToolCallPart("c1", "view_env", {}),)),
            Item(role="tool", parts=(ToolResultPart("c1", "segment", "{}"),)),
        ),
        # Duplicate ToolCallPart call_id in same assistant item
        _req(
            Item(role="user", parts=(TextPart("hi"),)),
            Item(
                role="assistant",
                parts=(
                    ToolCallPart("c1", "view_env", {}),
                    ToolCallPart("c1", "segment", {}),
                ),
            ),
            Item(role="tool", parts=(ToolResultPart("c1", "view_env", "{}"),)),
        ),
        # Duplicate ToolResultPart for already-answered call_id
        _req(
            Item(role="user", parts=(TextPart("hi"),)),
            Item(role="assistant", parts=(ToolCallPart("c1", "view_env", {}),)),
            Item(role="tool", parts=(ToolResultPart("c1", "view_env", "{}"),)),
            Item(role="tool", parts=(ToolResultPart("c1", "view_env", "{}"),)),
        ),
        # Unmatched pending ToolCallPart before next user item
        _req(
            Item(role="user", parts=(TextPart("hi"),)),
            Item(
                role="assistant",
                parts=(
                    ToolCallPart("c1", "view_env", {}),
                    ToolCallPart("c2", "segment", {}),
                ),
            ),
            Item(role="tool", parts=(ToolResultPart("c1", "view_env", "{}"),)),
            Item(role="user", parts=(TextPart("skip c2"),)),
        ),
        # ThinkingPart outside assistant or empty
        _req(Item(role="user", parts=(ThinkingPart("not allowed"),))),
        _req(
            Item(role="user", parts=(TextPart("hi"),)),
            Item(role="assistant", parts=(ThinkingPart(""),)),
            Item(role="user", parts=(TextPart("next"),)),
        ),
        # Empty ToolCallPart / ToolResultPart identifiers
        _req(
            Item(role="user", parts=(TextPart("hi"),)),
            Item(role="assistant", parts=(ToolCallPart("", "view_env", {}),)),
            Item(role="user", parts=(TextPart("next"),)),
        ),
        _req(
            Item(role="user", parts=(TextPart("hi"),)),
            Item(role="assistant", parts=(ToolCallPart("c1", "", {}),)),
            Item(role="user", parts=(TextPart("next"),)),
        ),
        _req(
            Item(role="user", parts=(TextPart("hi"),)),
            Item(role="assistant", parts=(ToolCallPart("c1", "view_env", {}),)),
            Item(role="tool", parts=(ToolResultPart("c1", "", "{}"),)),
        ),
        # ToolResultPart in assistant item
        _req(
            Item(role="user", parts=(TextPart("hi"),)),
            Item(role="assistant", parts=(ToolResultPart("c1", "view_env", "{}"),)),
            Item(role="user", parts=(TextPart("next"),)),
        ),
    ]
    for bad in invalid_cases:
        with pytest.raises(InvalidRequestError):
            validate_request(bad)


def test_base_context_strategy_is_abstract() -> None:
    with pytest.raises(TypeError, match="build_request"):
        BaseContextStrategy()  # type: ignore[abstract]


def test_validate_request_checks_tool_call_raw_arguments() -> None:
    from rpent.planner.context.types import dump_json_strict, estimate_tokens

    args = {"z": 1, "a": 2}
    raw = '{\n    "z": 1,\n    "a": 2\n}' + (" " * 80)
    req_without_raw = _req(
        Item(role="user", parts=(TextPart("hi"),)),
        Item(role="assistant", parts=(ToolCallPart("c1", "view_env", args),)),
        Item(role="tool", parts=(ToolResultPart("c1", "view_env", "{}"),)),
    )
    req_with_raw = _req(
        Item(role="user", parts=(TextPart("hi"),)),
        Item(
            role="assistant",
            parts=(ToolCallPart("c1", "view_env", args, raw_arguments=raw),),
        ),
        Item(role="tool", parts=(ToolResultPart("c1", "view_env", "{}"),)),
    )
    tokens_without = validate_request(req_without_raw)
    tokens_with = validate_request(req_with_raw)
    assert tokens_with > tokens_without
    assert tokens_with - tokens_without == (
        estimate_tokens(raw) - estimate_tokens(dump_json_strict(args))
    )

    bad = _req(
        Item(role="user", parts=(TextPart("hi"),)),
        Item(
            role="assistant",
            parts=(ToolCallPart("c1", "view_env", {}, raw_arguments=123),),  # type: ignore[arg-type]
        ),
        Item(role="tool", parts=(ToolResultPart("c1", "view_env", "{}"),)),
    )
    with pytest.raises(InvalidRequestError, match="raw_arguments"):
        validate_request(bad)


def test_context_package_import_stays_lightweight() -> None:
    import subprocess
    import sys

    code = (
        "import sys; "
        "from rpent.planner.context import BaseContextStrategy, Request; "
        "from rpent.planner.context.history import ConversationHistory; "
        "from rpent.planner.context.reconstructed_history import ReconstructedHistoryStrategy; "
        "assert 'rpent.tools' not in sys.modules and 'imageio' not in sys.modules; "
        "assert ReconstructedHistoryStrategy is not None"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_rollout_frames_leave_label_empty_wire_clean_and_preserve_media_type() -> None:
    from rpent.planner.context.adapters import request_to_openai_messages
    from rpent.planner.context.history import _opening_item, _tool_return_item
    from rpent.planner.context.prefix_compaction import (
        file_id_for,
        placeholder_image_url,
    )
    from rpent.planner.context.types import ObservationSnapshot
    from rpent.tools.observation import CameraMetadata

    webp_bytes = b"RIFF\x00\x00\x00\x00WEBPfake"
    meta = CameraMetadata(
        camera="wrist", step=0, image_shape=(4, 4), media_type="image/webp"
    )
    opening = _opening_item(
        "Start.",
        initial_images=(webp_bytes,),
        initial_image_metadata=(meta,),
        turn=1,
    )
    assert opening is not None
    open_texts = [p.text for p in opening.parts if isinstance(p, TextPart)]
    assert any('camera="wrist"' in t for t in open_texts)
    open_img = next(p for p in opening.parts if isinstance(p, ImagePart))
    assert open_img.label == ""
    assert open_img.metadata is None
    assert open_img.media_type == "image/webp"
    assert placeholder_image_url(open_img) == f"rpent-image://{file_id_for(webp_bytes)}"

    tool_item = _tool_return_item(
        tool_name="view_env",
        tool_call_id="c1",
        text="ok",
        images=(webp_bytes,),
        image_envelope=("", ""),
        image_metadata=(meta,),
        turn=1,
    )
    expected_tag = (
        f'<tool_result tool_name="view_env" tool_call_id="c1" '
        f'file_id="{file_id_for(webp_bytes)}">'
    )
    assert any(
        isinstance(p, TextPart) and p.text == expected_tag for p in tool_item.parts
    )
    tool_img = next(p for p in tool_item.parts if isinstance(p, ImagePart))
    assert tool_img.label == ""
    assert tool_img.metadata is None
    assert tool_img.media_type == "image/webp"
    assert placeholder_image_url(tool_img) == f"rpent-image://{file_id_for(webp_bytes)}"

    req = _req(
        opening,
        Item(role="assistant", parts=(ToolCallPart("c1", "view_env", {}),), turn=1),
        tool_item,
    )
    wire = request_to_openai_messages(req)
    for msg in wire:
        content = msg.get("content")
        if isinstance(content, list):
            assert not any(
                part.get("type") == "text" and "[Image:" in part.get("text", "")
                for part in content
            )

    history = ConversationHistory(system_prompt="sys")
    history.append_turn_observation(
        ObservationSnapshot(
            state={"step": 2},
            images=(ImagePart(data=webp_bytes, metadata=meta),),
            step_index=2,
        ),
        turn=2,
    )
    obs_texts = [p.text for p in history.items[0].parts if isinstance(p, TextPart)]
    assert any('camera="wrist"' in t for t in obs_texts)
    assert not any("Current camera:" in t for t in obs_texts)
    obs_img = next(p for p in history.items[0].parts if isinstance(p, ImagePart))
    assert obs_img.label == ""
    assert obs_img.media_type == "image/webp"


def test_validate_request_estimated_tokens_override_and_validation() -> None:
    """validate_request honors valid estimated_tokens overrides and rejects invalid ones."""
    req = _req(Item(role="user", parts=(TextPart("hello world"),)))

    assert validate_request(req, estimated_tokens=0) == 0
    assert validate_request(req, max_input_tokens=50, estimated_tokens=42) == 42
    assert validate_request(req, max_input_tokens=42, estimated_tokens=42) == 42

    with pytest.raises(InputTokenBudgetExceeded) as exc_info:
        validate_request(req, max_input_tokens=10, estimated_tokens=11)
    assert exc_info.value.estimated_tokens == 11
    assert exc_info.value.limit == 10

    for bad_estimate in (True, -1, "x"):
        with pytest.raises(
            ValueError, match="estimated_tokens must be a non-negative integer"
        ):
            validate_request(req, estimated_tokens=bad_estimate)  # type: ignore[arg-type]


def test_append_cell_deduplicates_payload_and_preserves_reconstructed_jsonl() -> None:
    """append_cell omits duplicate code/note and strips state/images while rendering identically."""
    raw_call = {
        "tool": "move",
        "arguments": {"dx": 0.1},
        "result": {
            "result": {"ok": True, "images": [b"huge"], "image": b"huge2"},
            "state": {"step": 1, "joints": [0.0, 0.1]},
        },
    }
    history = ConversationHistory(system_prompt="sys")
    history.append_cell(
        cell_id=1,
        turn=1,
        code="robo.move(dx=0.1)",
        calls=[raw_call],
        elapsed_s=0.5,
        stop_reason="completed",
        assistant_note="stepping forward",
    )

    tool_item = history.items[1]
    assert isinstance(tool_item.parts[0], ToolResultPart)
    cell_payload = tool_item.parts[0].content["cell"]
    assert "code" not in cell_payload
    assert "assistant_note" not in cell_payload

    stored_call = tool_item.parts[0].content["calls"][0]
    assert stored_call == {
        "tool": "move",
        "arguments": {"dx": 0.1},
        "result": {"ok": True},
    }

    # Verify ReconstructedHistoryStrategy produces byte-identical JSONL vs raw unstripped history.
    raw_history = ConversationHistory(system_prompt="sys")
    raw_history.items.append(history.items[0])
    raw_history.items.append(
        Item(
            role="tool",
            parts=(
                ToolResultPart(
                    call_id="cell_000001",
                    name="python",
                    content={
                        "cell": {
                            **cell_payload,
                            "code": "robo.move(dx=0.1)",
                            "assistant_note": "stepping forward",
                        },
                        "calls": [raw_call],
                    },
                    is_error=False,
                ),
            ),
            turn=1,
        )
    )
    strategy = ReconstructedHistoryStrategy()
    req_compact = strategy.build_request(
        TurnContext(turn=2, system_prompt="sys", items=tuple(history.items))
    )
    req_raw = strategy.build_request(
        TurnContext(turn=2, system_prompt="sys", items=tuple(raw_history.items))
    )
    assert req_compact.items[0].parts[0].text == req_raw.items[0].parts[0].text  # type: ignore[union-attr]


def test_append_turn_observation_replace_trailing_user() -> None:
    """replace_trailing_user overwrites the trailing user item and resets stale usage anchor."""
    from rpent.planner.context.types import ObservationSnapshot

    history = ConversationHistory(system_prompt="sys")
    history.append_opening("first")
    history.record_usage(123)
    assert history._last_usage_item_count == 1

    history.append_turn_observation(
        ObservationSnapshot(state={"step": 2}),
        turn=2,
        replace_trailing_user=True,
    )
    assert len(history.items) == 1
    assert history.items[0].turn == 2
    assert history.last_usage == 0
    assert history._last_usage_item_count is None


def test_default_strategy_is_non_persisting_and_preserves_history() -> None:
    """Default BaseContextStrategy has persist_history=False and leaves history untouched."""

    class _ViewStrategy(BaseContextStrategy):
        name = "view"

        def build_request(self, ctx: TurnContext) -> Request:
            return Request(
                system=f"view:{ctx.system_prompt}",
                items=(
                    Item(role="user", parts=(TextPart("projected"),), turn=ctx.turn),
                ),
            )

    strategy = _ViewStrategy()
    assert BaseContextStrategy.persist_history is False
    assert strategy.persist_history is False

    history = ConversationHistory(system_prompt="sys", strategy=strategy)
    history.append_opening("opening")
    history.append_cell(cell_id=1, turn=1, code="x = 1")
    snapshot = list(history.items)

    req1, compacted1 = history.build_turn_request(turn=1)
    assert compacted1 is False
    assert req1.items[0].parts[0].text == "projected"  # type: ignore[union-attr]
    assert history.items == snapshot
    assert history.compaction_count == 0

    req2, compacted2 = history.build_turn_request(turn=2, force=True)
    assert compacted2 is False
    assert req2.items[0].parts[0].text == "projected"  # type: ignore[union-attr]
    assert history.items == snapshot
    assert history.compaction_count == 0
