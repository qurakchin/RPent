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

import asyncio
import json
from typing import Any, cast

from pydantic_ai import (
    BinaryContent,
    CallToolsNode,
    ModelRequestNode,
    ModelSettings,
    RetryPromptPart,
    RunContext,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.capabilities.abstract import AgentNode, NodeResult
from pydantic_ai.messages import ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.result import FinalResult
from pydantic_graph import End

from rpent.planner.stateless.history import HistoryStore, ToolCallRecord
from rpent.planner.stateless.observation import ObservationCollector
from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools

_NO_CODE_RETRY_PROMPT = (
    "No Python cell was executed. Call the python tool to take action, or call "
    "robo.finish(...) inside Python when the task is complete."
)
_PYTHON_TOOL = "python"


class StatelessDrainTimeout(TimeoutError):
    """A turn-boundary drain that could not finish before the run deadline.

    The drain is bounded by the run deadline, so the api loop reports this as
    its own timeout instead of a planner failure.
    """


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


def _is_cell_limit_refusal(content: Any) -> bool:
    """Whether a python tool return is the harness's refusal of an extra cell."""
    items = content if isinstance(content, (list, tuple)) else [content]
    for item in items:
        if not isinstance(item, str):
            continue
        try:
            payload = json.loads(item)
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("code") == "cell_limit":
            return True
    return False


def _render_tool_content(content: Any) -> str:
    """Render a tool return payload as text, naming images instead of inlining them."""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        chunks: list[str] = []
        for item in content:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, BinaryContent):
                chunks.append("[image attached to the tool result]")
            else:
                chunks.append(json.dumps(item, ensure_ascii=False, default=str))
        return "\n".join(chunks)
    return json.dumps(content, ensure_ascii=False, default=str)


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
        deadline_s: float,
    ) -> None:
        if max_no_code_retries < 0:
            raise ValueError("max_no_code_retries must be non-negative")
        self._policy_tools = policy_tools
        self._observation_collector = observation_collector
        self._task_prompt = task_prompt
        self._system_prompt = system_prompt
        self._context_window = context_window
        self._max_no_code_retries = max_no_code_retries
        self._deadline_s = deadline_s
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

    def _record_tool_calls(self, node: CallToolsNode, result: ModelRequestNode) -> None:
        """Keep top-level tool calls and their outcomes in the rebuilt history.

        Every request is rebuilt from ``HistoryStore`` alone, so a call made
        outside a Python cell would otherwise vanish: the planner would never
        see the answer it asked for. Python cells are already recorded through
        the cell callback and are skipped here, except an extra cell the
        harness refused, which ran nothing and keeps its reason. A call the SDK
        rejected ran no tool at all and is kept with the reason it was refused.
        """
        calls = {
            part.tool_call_id: part
            for part in node.model_response.parts
            if isinstance(part, ToolCallPart)
        }
        for part in result.request.parts:
            call = calls.get(part.tool_call_id)
            arguments = json.dumps(
                call.args_as_dict() if call is not None else {},
                ensure_ascii=False,
                default=str,
            )
            if isinstance(part, RetryPromptPart):
                self._history.append_tool_call(
                    ToolCallRecord(
                        turn=self._turn,
                        tool_name=part.tool_name or "(unknown tool)",
                        arguments=arguments,
                        result=_render_tool_content(part.content),
                        rejected=True,
                    )
                )
                continue
            if not isinstance(part, ToolReturnPart):
                continue
            refused = part.tool_name == _PYTHON_TOOL and _is_cell_limit_refusal(
                part.content
            )
            if part.tool_name == _PYTHON_TOOL and not refused:
                continue
            self._history.append_tool_call(
                ToolCallRecord(
                    turn=self._turn,
                    tool_name=part.tool_name,
                    arguments=arguments,
                    result=_render_tool_content(part.content),
                    rejected=refused,
                )
            )

    async def before_model_request(
        self,
        ctx: RunContext[Any],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        """Replace message history with a fresh history-first stateless prompt."""
        del ctx
        self._turn += 1
        # An external robot stop is sticky until a caller resumes it. The api
        # loop resumes at every run start, and a stateless episode is a single
        # run, so each rebuilt request is the only other boundary. Draining
        # waits for calls the previous turn left in flight, so it runs off this
        # loop and gives up at the run deadline instead of wedging the loop.
        try:
            await asyncio.to_thread(
                self._policy_tools.resume_calls,
                max(0.0, self._deadline_s - asyncio.get_running_loop().time()),
            )
        except TimeoutError as exc:
            raise StatelessDrainTimeout(str(exc)) from exc
        self._policy_tools.begin_turn(self._turn)
        snapshot = await asyncio.to_thread(self._observation_collector.collect)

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
            if isinstance(result, ModelRequestNode):
                self._record_tool_calls(node, result)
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
