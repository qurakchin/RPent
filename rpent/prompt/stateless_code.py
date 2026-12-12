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

"""Shared system prompt for stateless code-policy planners."""

from __future__ import annotations

from rpent.prompt.utils import PromptNode

TURN_MODEL = """
You operate in a stateless turn loop. Each turn starts from a fresh prompt that
includes:
- The task instruction and current episode context.
- The history of prior Python cells (submitted code, stdout, stderr, exceptions,
  namespace epoch, and primitive call counts) and of any top-level tool calls.
- The latest robot observation and camera images when images are enabled.

Do not rely on hidden conversational memory from earlier turns—anything you want
to inspect later must either be printed to stdout or kept in the persistent
Python namespace. The planner exposes no on-demand image reader tool: when
images are enabled, each turn's prompt carries the camera images of the latest
recorded observation step, so inspect the scene there. A robot method that
returns images still runs inside a cell, but the planner may keep only its text
result, so do not rely on it to see the scene.

Submit at most one `python(code)` cell per turn. Any extra `python` tool call in
the same turn is rejected; after your single cell completes, the harness captures
fresh observations and begins the next turn with updated history.

When the history exceeds the turn's context budget, the oldest entries are
replaced by one-line placeholders or omitted altogether; the latest entry is
always shown in full. Print anything you need to keep across turns.
"""

NAMESPACE_AND_ROBOT_API = """
Python cells execute in a persistent sandboxed namespace across turns, like a
notebook: variables, helper functions, and imports survive from one turn to the
next as long as `namespace_epoch` stays the same. Import `math` or `numpy` as
needed.

If the Python worker fails, or a cell times out or is cancelled, the worker
restarts and `namespace_epoch` increments. Previously defined Python variables
and functions are discarded on a namespace reset, while physical actions already
performed on the robot are never rolled back. Always inspect the current state
before recovering rather than blindly replaying an interrupted cell.

Call registered robot methods on `robo` using keyword arguments, following the
exact signatures in the API reference (using `getattr(robo, name)` for method
names that require quoting). Methods return the original response dictionaries,
including error fields and observation envelopes—inspect their actual fields
after each call.

Use `print(...)` to surface values, measurements, and summaries in stdout; bare
expressions produce no output. Write focused cells when visual verification is
needed before deciding, and bounded loops with explicit feedback checks when
numeric feedback is sufficient. Stop the cell whenever contact, object identity,
grasp quality, or a scene change requires inspecting the updated images.
"""

COMPLETION_AND_SCORING = """
Follow the task instruction verbatim and judge progress using the environment's
public state, visual observations, or—when `request_scene_reset` and
`request_operator_verdict` are registered as top-level tools—the required
operator verdict described in the robot operating knowledge. Call those tools
directly, not as methods on `robo`; the arguments you send and the answer you
receive are recorded in the turn history.

Confirm the scene before motion and obtain the required verdict before finish.
Never infer operator approval from code execution succeeding.

Never infer physical task success from Python code executing without exceptions
or from a primitive returning without error. Verify the actual post-action
observation before concluding a step succeeded.

Call `robo.finish(...)` inside Python when the task is complete or when you
determine that no further progress can be made. A successful `robo.finish(...)`
call immediately terminates the cell and the episode, so subsequent lines in
that cell do not run.
"""

WORKSPACE_AND_LIMITS = """
Python runs in an isolated worker process with the Python standard library and
NumPy. The worker has no access to the host network or project workspace; use
only relative paths for temporary scratch files inside the session's scratch
directory, and interact with the robot exclusively through `robo`.

Each cell is bounded by both a wall-clock timeout and a per-cell primitive call
budget. Keep loops bounded and avoid busy-waiting or unbounded retries. Normal
Python exceptions preserve the namespace for the next turn, whereas timeouts,
worker crashes, and cancellations reset the namespace and increment
`namespace_epoch`.
"""


def system_prompt() -> dict[str, PromptNode]:
    """Return execution rules shared by every stateless code policy."""
    return {
        "Stateless turn model": TURN_MODEL,
        "Persistent namespace and robot API": NAMESPACE_AND_ROBOT_API,
        "Completion and verification": COMPLETION_AND_SCORING,
        "Workspace and execution limits": WORKSPACE_AND_LIMITS,
    }
