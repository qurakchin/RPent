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

"""Stateless per-turn history-first compaction capability for Pydantic AI."""

from __future__ import annotations

from typing import Any, cast

from pydantic_ai import (
    BinaryContent,
    CallToolsNode,
    ModelRequestNode,
    ModelSettings,
    RunContext,
    TextPart,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.capabilities.abstract import AgentNode, NodeResult
from pydantic_ai.messages import ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.result import FinalResult
from pydantic_graph import End

from rpent.planner.stateless.history import HistoryStore
from rpent.planner.stateless.observation import ObservationCollector
from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools

_NO_CODE_RETRY_PROMPT = (
    "No Python cell was executed. Call the python tool to take action, or call "
    "robo.finish(...) inside Python when the task is complete."
)


def _extract_plain_text(node: AgentNode[Any], result: End[FinalResult[Any]]) -> str:
    """Extract plain assistant text from an End result or CallToolsNode response."""
    final_result = result.data
    if isinstance(final_result, FinalResult) and isinstance(final_result.output, str):
        text = final_result.output.strip()
        if text:
            return text
    if isinstance(node, CallToolsNode):
        chunks = [
            part.content.strip()
            for part in node.model_response.parts
            if isinstance(part, TextPart) and part.content.strip()
        ]
        if chunks:
            return "\n".join(chunks)
    return ""


class StatelessCompaction(AbstractCapability[Any]):
    """Rebuild each model request from deterministic history and fresh observation.

    Each turn increments the turn counter, resets per-turn cell admission on
    ``StatelessCodePolicyTools``, collects a read-only observation snapshot,
    and replaces ``request_context.messages`` with a single system+user request
    containing the history-first Markdown prompt and current camera images.
    """

    def __init__(
        self,
        policy_tools: StatelessCodePolicyTools,
        observation_collector: ObservationCollector,
        task_prompt: str,
        system_prompt: str,
        *,
        context_window: int | None = None,
        max_no_code_retries: int = 3,
        history: HistoryStore | None = None,
    ) -> None:
        if max_no_code_retries < 0:
            raise ValueError("max_no_code_retries must be non-negative")
        self._policy_tools = policy_tools
        self._observation_collector = observation_collector
        self._task_prompt = task_prompt
        self._system_prompt = system_prompt
        self._context_window = context_window
        self._max_no_code_retries = max_no_code_retries
        self._history = history if history is not None else HistoryStore()
        self._turn = 0
        self._no_code_retries = 0
        self._no_code_budget_exhausted = False
        self._pending_nudge = ""
        self._policy_tools.set_cell_callback(self._history.append_cell)

    @property
    def history(self) -> HistoryStore:
        """Return the in-memory cell and note history store."""
        return self._history

    @property
    def turn(self) -> int:
        """Return the number of model requests prepared so far."""
        return self._turn

    @property
    def no_code_budget_exhausted(self) -> bool:
        """Return whether the run ended without a finish after the no-code retries."""
        return self._no_code_budget_exhausted

    def close(self) -> None:
        """Detach the cell-record callback from the underlying policy toolkit."""
        self._policy_tools.set_cell_callback(None)

    async def before_model_request(
        self,
        ctx: RunContext[Any],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        """Replace message history with a fresh history-first stateless prompt."""
        del ctx
        self._turn += 1
        self._policy_tools.begin_turn(self._turn)
        snapshot = self._observation_collector.collect()

        prompt_text = self._history.render_history_first_prompt(
            task_prompt=self._task_prompt,
            observation_summary=snapshot.summary,
            current_turn=self._turn,
            context_window=self._context_window,
            image_count=len(snapshot.images),
        )
        if self._pending_nudge:
            # This request replaces every message, including the retry node that
            # carried the nudge, so the instruction rides on the rebuilt prompt.
            prompt_text = f"{prompt_text}\n\n{self._pending_nudge}"
            self._pending_nudge = ""
        user_parts: list[Any] = [prompt_text]
        for img in snapshot.images:
            user_parts.append(
                BinaryContent(data=img.image_bytes, media_type=img.media_type)
            )

        request_context.messages = [
            ModelRequest(
                parts=[
                    SystemPromptPart(content=self._system_prompt),
                    UserPromptPart(content=user_parts),
                ]
            )
        ]

        settings = dict(request_context.model_settings or {})
        settings["parallel_tool_calls"] = False
        request_context.model_settings = cast(ModelSettings, settings)
        return request_context

    async def after_node_run(
        self,
        ctx: RunContext[Any],
        *,
        node: AgentNode[Any],
        result: NodeResult[Any],
    ) -> NodeResult[Any]:
        """Short-circuit after finish and retry plain-text no-code responses."""
        del ctx
        if isinstance(node, CallToolsNode):
            if self._policy_tools.cells_in_turn > 0:
                self._no_code_retries = 0
            if self._policy_tools.finish_result is not None:
                return End(FinalResult(output=self._policy_tools.finish_result))

        if isinstance(result, End):
            if self._policy_tools.finish_result is not None:
                return End(FinalResult(output=self._policy_tools.finish_result))
            text = _extract_plain_text(node, result)
            if text:
                self._history.append_note(self._turn, text)
            if self._no_code_retries < self._max_no_code_retries:
                self._no_code_retries += 1
                self._pending_nudge = _NO_CODE_RETRY_PROMPT
                return ModelRequestNode(
                    request=ModelRequest(
                        parts=[UserPromptPart(content=_NO_CODE_RETRY_PROMPT)]
                    )
                )
            self._no_code_budget_exhausted = True

        return result
