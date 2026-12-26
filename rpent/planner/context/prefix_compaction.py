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

"""KV-cache-friendly prefix compaction and visual token estimation for ``Request``."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from rpent.planner.context._tokens import (
    DEFAULT_VISION_TOKENS as DEFAULT_VISION_TOKENS,
)
from rpent.planner.context._tokens import (
    IMAGE_OMITTED as IMAGE_OMITTED,
)
from rpent.planner.context._tokens import (
    IMAGE_PLACEHOLDER_PREFIX as IMAGE_PLACEHOLDER_PREFIX,
)
from rpent.planner.context._tokens import (
    RETRY_FEEDBACK_PREFIX as RETRY_FEEDBACK_PREFIX,
)
from rpent.planner.context._tokens import (
    VisionTokenConfig as VisionTokenConfig,
)
from rpent.planner.context._tokens import (
    _noop_image_url as _noop_image_url,
)
from rpent.planner.context._tokens import (
    _text_chunks as _text_chunks,
)
from rpent.planner.context._tokens import (
    count_image_tokens as count_image_tokens,
)
from rpent.planner.context._tokens import (
    count_image_tokens_from_size as count_image_tokens_from_size,
)
from rpent.planner.context._tokens import (
    estimate_openai_request_tokens as estimate_openai_request_tokens,
)
from rpent.planner.context._tokens import (
    file_id_for as file_id_for,
)
from rpent.planner.context._tokens import (
    is_retry_item as is_retry_item,
)
from rpent.planner.context._tokens import (
    item_image_tokens as item_image_tokens,
)
from rpent.planner.context._tokens import (
    item_images as item_images,
)
from rpent.planner.context._tokens import (
    next_prompt_tokens as next_prompt_tokens,
)
from rpent.planner.context._tokens import (
    placeholder_image_url as placeholder_image_url,
)
from rpent.planner.context._tokens import (
    request_token_size as request_token_size,
)
from rpent.planner.context._tokens import (
    smart_resize_dimensions as smart_resize_dimensions,
)
from rpent.planner.context.strategy import (
    BaseContextStrategy,
    Request,
    TurnContext,
)
from rpent.planner.context.types import (
    ImagePart,
    Item,
    TextPart,
    ThinkingPart,
    ToolResultPart,
    dump_json_strict,
)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class PrefixCompactionConfig:
    """Two-tier history compaction: prune old images/thinking first, then slide window."""

    max_messages: int | None = 80
    keep_messages: int = 6
    context_window: int | None = 262144
    max_fraction: float | None = 0.7
    max_tokens: int | None = None
    preserve_first_user_message: bool = True
    keep_recent_images: int = 2
    keep_recent_thinking: int = 2
    preserve_opening_images: bool = True

    def __post_init__(self) -> None:
        if not _is_strict_int(self.keep_messages) or self.keep_messages < 1:
            raise ValueError("keep_messages must be a positive integer")
        for field_name, val in (
            ("keep_recent_images", self.keep_recent_images),
            ("keep_recent_thinking", self.keep_recent_thinking),
        ):
            if not _is_strict_int(val) or val < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        for field_name, val in (
            ("max_messages", self.max_messages),
            ("max_tokens", self.max_tokens),
            ("context_window", self.context_window),
        ):
            if val is not None and (not _is_strict_int(val) or val < 1):
                raise ValueError(f"{field_name} must be a positive integer or None")
        if self.max_fraction is not None and (
            isinstance(self.max_fraction, bool)
            or not isinstance(self.max_fraction, (int, float))
            or not math.isfinite(self.max_fraction)
            or not 0 < self.max_fraction <= 1
        ):
            raise ValueError("max_fraction must be a finite number in (0, 1]")

    def resolve_token_limit(self, window: int | None = None) -> int | None:
        """Resolve the effective compaction token limit for ``window``."""
        eff_window = self.context_window if window is None else window
        frac_limit = (
            max(1, int(eff_window * self.max_fraction))
            if eff_window is not None and self.max_fraction is not None
            else None
        )
        if frac_limit is not None and self.max_tokens is not None:
            return min(frac_limit, self.max_tokens)
        return frac_limit if frac_limit is not None else self.max_tokens


DEFAULT_PREFIX_COMPACTION = PrefixCompactionConfig(
    max_messages=None,
    context_window=64_000,
    max_fraction=0.75,
    max_tokens=None,
)


def find_safe_cutoff(items: Sequence[Item], keep_messages: int) -> int:
    """Return earliest index >= 0 keeping at least ``keep_messages`` without splitting tool/retry pairs."""
    if keep_messages <= 0 or len(items) <= keep_messages:
        return 0
    cutoff = len(items) - keep_messages
    while cutoff > 0 and (items[cutoff].role == "tool" or is_retry_item(items[cutoff])):
        cutoff -= 1
    return cutoff


def _prune_request_items(
    items: list[Item],
    *,
    keep_recent_images: int,
    keep_recent_thinking: int,
    preserve_opening_images: bool,
) -> bool:
    """Keep recent image observations and reasoning independently, newest first."""
    images = keep_recent_images
    thinking = keep_recent_thinking
    changed = False
    for i in reversed(range(len(items))):
        item = items[i]
        has_images = any(isinstance(part, ImagePart) for part in item.parts)
        if has_images and (i or not preserve_opening_images):
            if images:
                images -= 1
                continue
            items[i] = Item(
                role=item.role,
                parts=tuple(
                    TextPart(IMAGE_OMITTED) if isinstance(part, ImagePart) else part
                    for part in item.parts
                ),
                turn=item.turn,
            )
            changed = True
        elif item.role == "assistant" and any(
            isinstance(part, ThinkingPart) for part in item.parts
        ):
            if thinking:
                thinking -= 1
                continue
            remaining = tuple(
                part for part in item.parts if not isinstance(part, ThinkingPart)
            )
            if remaining:
                items[i] = Item(role=item.role, parts=remaining, turn=item.turn)
                changed = True
            elif len(items) > 1:
                prev_flushes_user = items[i - 1].role == "user" or (
                    items[i - 1].role == "tool"
                    and any(
                        not isinstance(part, ToolResultPart)
                        for part in items[i - 1].parts
                    )
                )
                if (
                    0 < i < len(items) - 1
                    and prev_flushes_user
                    and items[i + 1].role == "user"
                ):
                    items[i] = Item(
                        role="assistant",
                        parts=(TextPart("[thinking omitted]"),),
                        turn=item.turn,
                    )
                else:
                    del items[i]
                changed = True
    return changed


class PrefixCompactionStrategy(BaseContextStrategy):
    """History strategy pruning older images/thinking first, then sliding turns."""

    name: str = "prefix_compaction"
    persist_history: ClassVar[bool] = True

    def __init__(
        self,
        config: PrefixCompactionConfig = DEFAULT_PREFIX_COMPACTION,
        *,
        tools: Sequence[Mapping[str, Any]] = (),
        count_text: Callable[[str], int] | None = None,
        count_image_tokens_fn: Callable[[bytes], int] | None = None,
    ) -> None:
        self.config = config
        self.tools = tuple(tools)
        self.count_text = count_text
        self.count_image_tokens = count_image_tokens_fn

    def token_counters(
        self,
    ) -> tuple[Callable[[str], int] | None, Callable[[bytes], int] | None]:
        """Return configured text and image token-counting callbacks."""
        return self.count_text, self.count_image_tokens

    def default_tools(self) -> tuple[Mapping[str, Any], ...] | None:
        """Return default tool schemas owned by this strategy, if any."""
        return self.tools or None

    def estimate_tokens(
        self,
        request: Request,
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        count_text: Callable[[str], int] | None = None,
        count_image_tokens: Callable[[bytes], int] | None = None,
    ) -> int:
        """Estimate OpenAI-wire prompt tokens including tool schemas and patch-grid images."""
        eff_tools = (self.tools or None) if tools is None else (tools or None)
        eff_text = self.count_text if count_text is None else count_text
        eff_img = (
            self.count_image_tokens
            if count_image_tokens is None
            else count_image_tokens
        )
        return request_token_size(
            request,
            eff_tools,
            count_text=eff_text,
            count_image_tokens_fn=eff_img,
        )[0]

    def build_request(self, ctx: TurnContext) -> Request:
        """Build a compacted ``Request`` while preserving tool-call/retry pairing."""
        request = Request(system=ctx.system_prompt, items=ctx.items)
        raw_items = request.items
        if not raw_items:
            return request
        if not ctx.force_compact and len(raw_items) <= 1:
            return request

        cfg = self.config
        tools = (self.tools or None) if ctx.tools is None else (ctx.tools or None)
        text_counter = ctx.count_text if ctx.count_text is not None else self.count_text
        image_counter = (
            ctx.count_image_tokens
            if ctx.count_image_tokens is not None
            else self.count_image_tokens
        )
        window = ctx.budget.window if ctx.budget is not None else None
        limit = cfg.resolve_token_limit(window)
        force = ctx.force_compact
        current_tokens = ctx.current_tokens
        over_items = cfg.max_messages is not None and len(raw_items) > cfg.max_messages

        base_chars = 0
        if text_counter is None:
            if tools:
                base_chars += len(dump_json_strict(list(tools)))
            if request.system:
                base_chars += len(request.system)
        item_cache: dict[int, tuple[Item, int, int]] = {}

        def _item_size(item: Item) -> tuple[int, int]:
            cached = item_cache.get(id(item))
            if cached is not None and cached[0] is item:
                return cached[1], cached[2]
            chars = sum(map(len, _text_chunks((item,))))
            img_tokens = item_image_tokens(item, image_counter)
            item_cache[id(item)] = (item, chars, img_tokens)
            return chars, img_tokens

        def _estimate_key(seq: Sequence[Item]) -> tuple[int, int]:
            if text_counter is not None:
                return request_token_size(
                    Request(system=request.system, items=tuple(seq)),
                    tools,
                    text_counter,
                    image_counter,
                )
            total_chars = base_chars
            total_img_tokens = 0
            for item in seq:
                chars, img_tokens = _item_size(item)
                total_chars += chars
                total_img_tokens += img_tokens
            return math.ceil(total_chars / 4) + total_img_tokens, total_chars

        before_key: tuple[int, int] | None = None

        def _get_before_key() -> tuple[int, int]:
            nonlocal before_key
            if before_key is None:
                before_key = _estimate_key(raw_items)
            return before_key

        if force and current_tokens is None:
            est_tokens = _get_before_key()[0]
            eff_window = window if window is not None else cfg.context_window
            current_tokens = (
                max(est_tokens, eff_window) if eff_window is not None else est_tokens
            )
        elif current_tokens is None and limit is not None:
            current_tokens = _get_before_key()[0]

        if not (
            force
            or over_items
            or (
                limit is not None
                and current_tokens is not None
                and current_tokens > limit
            )
        ):
            return request

        b_key = _get_before_key()
        kept = list(raw_items)
        changed = _prune_request_items(
            kept,
            keep_recent_images=cfg.keep_recent_images,
            keep_recent_thinking=cfg.keep_recent_thinking,
            preserve_opening_images=cfg.preserve_opening_images,
        )
        current_key = _estimate_key(kept) if changed else b_key

        if changed and current_key < b_key and not over_items:
            net_saved = b_key[0] - current_key[0]
            within_limit = (
                limit is None
                or current_tokens is None
                or current_tokens - net_saved <= limit
            )
            if within_limit:
                return Request(system=request.system, items=tuple(kept))
        elif changed and current_key >= b_key:
            # Avoid retaining bloated placeholders when Tier-1 did not shrink.
            kept = list(raw_items)
            current_key = b_key

        cutoff = find_safe_cutoff(kept, cfg.keep_messages)
        start = (
            1
            if cfg.preserve_first_user_message and kept and kept[0].role == "user"
            else 0
        )
        if start == 1 and start < cutoff and kept[cutoff].role == "user":
            back = next(
                (
                    i
                    for i in range(cutoff - 1, start, -1)
                    if kept[i].role == "assistant"
                ),
                None,
            )
            if back is not None:
                cutoff = back
            else:
                fwd = next(
                    (
                        i
                        for i in range(cutoff + 1, len(kept))
                        if kept[i].role == "assistant"
                    ),
                    None,
                )
                cutoff = fwd if fwd is not None else start
        if start < cutoff:
            slid = kept[:start] + kept[cutoff:]
            slid_key = _estimate_key(slid)
            if slid_key < current_key or over_items:
                kept = slid
                current_key = slid_key

        net_saved = b_key[0] - current_key[0]
        still_over = (
            limit is not None
            and current_tokens is not None
            and current_tokens - net_saved > limit
        )
        step1_ran = False
        if force and (current_key >= b_key or still_over):
            # Step 1: prune remaining thinking while preserving configured images.
            cand_thinking = list(kept)
            if _prune_request_items(
                cand_thinking,
                keep_recent_images=cfg.keep_recent_images,
                keep_recent_thinking=0,
                preserve_opening_images=cfg.preserve_opening_images,
            ):
                cand_key = _estimate_key(cand_thinking)
                if cand_key < current_key:
                    kept = cand_thinking
                    current_key = cand_key
                    step1_ran = True
                    net_saved = b_key[0] - current_key[0]
                    still_over = (
                        limit is not None
                        and current_tokens is not None
                        and current_tokens - net_saved > limit
                    )

            # Step 2: only if still not shrunk or still over limit, prune remaining images.
            if current_key >= b_key or still_over:
                cand_images = list(kept)
                if _prune_request_items(
                    cand_images,
                    keep_recent_images=0,
                    keep_recent_thinking=0 if step1_ran else cfg.keep_recent_thinking,
                    preserve_opening_images=False,
                ):
                    cand_key = _estimate_key(cand_images)
                    if cand_key < current_key:
                        kept = cand_images
                        current_key = cand_key

        if current_key[0] > b_key[0]:
            return request
        if current_key >= b_key and (
            force or not over_items or len(kept) >= len(raw_items)
        ):
            return request
        result_items = tuple(kept)
        if result_items == raw_items:
            return request
        return Request(system=request.system, items=result_items)
