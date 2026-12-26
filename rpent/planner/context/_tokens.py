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

"""Neutral visual-token, image-placeholder, and retry helpers for context strategies."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from rpent.planner.context.adapters import item_to_openai_messages
from rpent.planner.context.strategy import Request
from rpent.planner.context.types import (
    ImagePart,
    Item,
    TextPart,
    ToolResultPart,
    dump_json_strict,
)
from rpent.utils.image import read_image_shape

IMAGE_OMITTED = "[image omitted]"
IMAGE_PLACEHOLDER_PREFIX = "rpent-image://"
RETRY_FEEDBACK_PREFIX = "Validation feedback:\n"


@dataclass(frozen=True)
class VisionTokenConfig:
    """Configurable patch-grid visual token estimator.

    Defaults match a 32x32 merged patch grid (``patch_size=16``, ``merge_size=2``,
    ``min_pixels=65_536``, ``max_pixels=16_777_216``). Pass a customized instance
    as ``count_image_tokens`` for other vision encoders.
    """

    patch_size: int = 16
    merge_size: int = 2
    min_pixels: int = 65_536
    max_pixels: int = 16_777_216
    fallback_tokens: int = 256

    def __post_init__(self) -> None:
        if (
            self.patch_size < 1
            or self.merge_size < 1
            or self.min_pixels < 1
            or self.max_pixels < self.min_pixels
            or self.fallback_tokens < 1
        ):
            raise ValueError("Invalid VisionTokenConfig parameters")

    @property
    def block_size(self) -> int:
        return self.patch_size * self.merge_size

    def __call__(self, png_bytes: bytes) -> int:
        return count_image_tokens(png_bytes, config=self)


DEFAULT_VISION_TOKENS = VisionTokenConfig()


def file_id_for(png_bytes: bytes) -> str:
    """Return a stable 6-character SHA-1 identifier for an image payload."""
    return hashlib.sha1(png_bytes).hexdigest()[:6]


def smart_resize_dimensions(
    height: int,
    width: int,
    *,
    factor: int = DEFAULT_VISION_TOKENS.block_size,
    min_pixels: int = DEFAULT_VISION_TOKENS.min_pixels,
    max_pixels: int = DEFAULT_VISION_TOKENS.max_pixels,
) -> tuple[int, int]:
    """Round ``(height, width)`` onto a merged-patch grid within pixel bounds."""
    if height <= 0 or width <= 0:
        return factor, factor
    h_bar = max(factor, round(height / factor) * factor)
    w_bar = max(factor, round(width / factor) * factor)
    if h_bar * w_bar > max_pixels:
        beta = math.sqrt((height * width) / max_pixels)
        h_bar = max(factor, math.floor(height / beta / factor) * factor)
        w_bar = max(factor, math.floor(width / beta / factor) * factor)
    elif h_bar * w_bar < min_pixels:
        beta = math.sqrt(min_pixels / (height * width))
        h_bar = math.ceil(height * beta / factor) * factor
        w_bar = math.ceil(width * beta / factor) * factor
    return h_bar, w_bar


def count_image_tokens_from_size(
    width: int,
    height: int,
    *,
    config: VisionTokenConfig = DEFAULT_VISION_TOKENS,
) -> int:
    """Return estimated merged-patch visual tokens for an image of ``(width, height)``."""
    block = config.block_size
    h_bar, w_bar = smart_resize_dimensions(
        height,
        width,
        factor=block,
        min_pixels=config.min_pixels,
        max_pixels=config.max_pixels,
    )
    return (h_bar // block) * (w_bar // block)


def count_image_tokens(
    png_bytes: bytes,
    *,
    config: VisionTokenConfig = DEFAULT_VISION_TOKENS,
) -> int:
    """Return estimated merged-patch visual tokens for encoded image bytes."""
    shape = read_image_shape(png_bytes)
    if shape is None:
        return config.fallback_tokens
    height, width = shape
    return count_image_tokens_from_size(width, height, config=config)


def item_images(item: Item) -> tuple[bytes, ...]:
    """Return all binary image payloads carried by ``item`` in order."""
    return tuple(part.data for part in item.parts if isinstance(part, ImagePart))


def item_image_tokens(
    item: Item,
    counter: Callable[[bytes], int] | None = None,
) -> int:
    """Return total visual token count across all images in ``item``."""
    count = count_image_tokens if counter is None else counter
    return sum(count(part.data) for part in item.parts if isinstance(part, ImagePart))


def is_retry_item(item: Item) -> bool:
    """Return whether ``item`` represents validation retry feedback."""
    if item.role == "tool" and item.parts:
        return all(
            isinstance(part, ToolResultPart)
            and part.is_error
            and isinstance(part.content, str)
            and part.content.startswith(RETRY_FEEDBACK_PREFIX)
            for part in item.parts
        )
    return (
        item.role == "user"
        and len(item.parts) == 1
        and isinstance(item.parts[0], TextPart)
        and item.parts[0].text.startswith(RETRY_FEEDBACK_PREFIX)
    )


def placeholder_image_url(part: ImagePart) -> str:
    """Return a compact placeholder URL for token estimation and prefix matching."""
    fid = part.label or file_id_for(part.data)
    return f"{IMAGE_PLACEHOLDER_PREFIX}{fid}"


def _noop_image_url(_part: ImagePart) -> str:
    return ""


def _text_chunks(
    items: Sequence[Item],
    *,
    system: str | None = None,
    tools: Sequence[Mapping[str, Any]] | None = None,
) -> Iterator[str]:
    if tools:
        yield dump_json_strict(list(tools))
    if system:
        yield system
    for item in items:
        for wire in item_to_openai_messages(
            item,
            include_tool_name=False,
            prefix_tool_error=False,
            image_url_fn=_noop_image_url,
        ):
            content = wire.get("content")
            if isinstance(content, str):
                yield content
            elif isinstance(content, list):
                for part in content:
                    if part.get("type") == "text":
                        yield str(part.get("text", ""))
            if wire.get("reasoning_content"):
                yield wire["reasoning_content"]
            if wire.get("tool_calls"):
                yield json.dumps(wire["tool_calls"], ensure_ascii=False)


def request_token_size(
    request: Request,
    tools: Sequence[Mapping[str, Any]] | None = None,
    count_text: Callable[[str], int] | None = None,
    count_image_tokens_fn: Callable[[bytes], int] | None = None,
) -> tuple[int, int]:
    """Return ``(tokens, total_chars)`` for token-budget and tie-break comparisons.

    ``total_chars`` is populated only when ``count_text is None``; otherwise ``0``.
    """
    text = _text_chunks(request.items, system=request.system, tools=tools)
    if count_text is not None:
        tokens = count_text("\n".join(text))
        total_chars = 0
    else:
        total_chars = sum(map(len, text))
        tokens = math.ceil(total_chars / 4)
    image_tokens = sum(
        item_image_tokens(item, count_image_tokens_fn) for item in request.items
    )
    return tokens + image_tokens, total_chars


def estimate_openai_request_tokens(
    request: Request,
    tools: Sequence[Mapping[str, Any]] | None = None,
    count_text: Callable[[str], int] | None = None,
    count_image_tokens_fn: Callable[[bytes], int] | None = None,
) -> int:
    """Estimate OpenAI Chat Completions prompt tokens for compaction triggers.

    Unlike :func:`rpent.planner.context.strategy.estimate_request_tokens` (which
    uses a fixed per-image allowance and omits tool schemas), this accounts for
    serialized ``tools`` JSON and patch-grid visual tokens and pairs with
    :func:`next_prompt_tokens` for incremental usage tracking.
    """
    return request_token_size(
        request,
        tools=tools,
        count_text=count_text,
        count_image_tokens_fn=count_image_tokens_fn,
    )[0]


def next_prompt_tokens(
    request: Request,
    tools: Sequence[Mapping[str, Any]],
    last_usage: int = 0,
    *,
    anchor_items: int | None = None,
    count_text: Callable[[str], int] | None = None,
    count_image_tokens_fn: Callable[[bytes], int] | None = None,
) -> int:
    """Add new observations to the last completed turn's measured token length."""
    items = request.items
    if last_usage and items:
        has_valid_anchor = anchor_items is not None and 0 <= anchor_items <= len(items)
        if has_valid_anchor:
            assert anchor_items is not None
            end = anchor_items
            if end == len(items):
                return last_usage
        elif items[-1].role == "user" and is_retry_item(items[-1]):
            end = len(items) - 1
        else:
            end = next(
                (
                    i
                    for i in range(len(items), 0, -1)
                    if items[i - 1].role == "assistant"
                ),
                0,
            )
        if end or has_valid_anchor:
            results = items[end:]
            if count_text is not None:
                delta = count_text("\n".join(_text_chunks(results)))
            else:
                prefix = sum(
                    map(
                        len,
                        _text_chunks(items[:end], system=request.system, tools=tools),
                    )
                )
                added = sum(map(len, _text_chunks(results)))
                delta = math.ceil((prefix + added) / 4) - math.ceil(prefix / 4)
            return (
                last_usage
                + delta
                + sum(item_image_tokens(m, count_image_tokens_fn) for m in results)
            )
    return estimate_openai_request_tokens(
        request,
        tools,
        count_text=count_text,
        count_image_tokens_fn=count_image_tokens_fn,
    )
