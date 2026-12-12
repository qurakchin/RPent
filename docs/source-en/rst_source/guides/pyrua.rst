.. _pyrua-mode:

PyRUA Mode
==========

Add ``--policy-mode code`` to enable PyRUA Mode so the planner can submit
a Python cell that calls multiple robot tools, inspects each result, and
branches or loops before returning. Variables persist across cells until a
timeout or cancellation clears them. In contrast, the default ``tools`` mode
can issue multiple calls in one turn, but cannot keep Python state or branch
on one call's result before issuing the next. For the method, see the
`PyRUA-Lean paper <https://arxiv.org/abs/2610.01939>`_.

The CLI and :doc:`Dashboard <dashboard>` support PyRUA with ``api``,
``claude_code``, ``codex``, ``gemini_cli``, and ``opencode``.

PyRUA Mode does not support task memory, action sequence export,
``--explore``, or ``--planner flash``; use the default ``tools`` mode when
you need those features.

Tool images are returned in cell replies by default; pass ``--no-images`` to
omit them. See the :doc:`CLI reference <cli>` for all options.

``--policy-mode stateless`` is a turn-by-turn variant of PyRUA for the ``api``
and ``codex`` planners; see :ref:`pyrua-stateless`.

.. _pyrua-sandbox:

Set Up the Sandbox
------------------

PyRUA uses ``nono`` on the RPent host to restrict Python cells' access to
host files and the network. This requires Linux with Landlock and seccomp
enabled.

On x86-64 Ubuntu, install ``nono`` in your user directory and check its version:

.. code-block:: bash

   sudo apt install libseccomp2
   curl -fLO https://github.com/nolabs-ai/nono/releases/download/v0.82.0/nono-v0.82.0-x86_64-unknown-linux-musl.tar.gz &&
   echo '2d81384d9025c7ff9c9e29b8f5e83d39cc6739ba37ba8a0c50fe50ceea4653de  nono-v0.82.0-x86_64-unknown-linux-musl.tar.gz' | sha256sum --check &&
   tar -xzf nono-v0.82.0-x86_64-unknown-linux-musl.tar.gz nono &&
   install -Dm755 nono "$HOME/.local/bin/nono" &&
   export PATH="$HOME/.local/bin:$PATH" &&
   nono --version

``export PATH`` applies only to the current shell; add
``export PATH="$HOME/.local/bin:$PATH"`` to ``~/.bashrc`` (or your shell
profile) so new terminals find ``nono``.

For other Linux setups, install the package that provides
``libseccomp.so.2`` on your distribution and choose the matching CPU
archive from the
`nono v0.82.0 release <https://github.com/nolabs-ai/nono/releases/tag/v0.82.0>`_.

Run a Task (LIBERO-PRO Example)
-------------------------------

PyRUA works with any RPent robot or simulator—add ``--policy-mode code`` to
its usual command. The walkthrough below uses LIBERO-PRO as an example.

Check the GPU requirements in :doc:`../get_started/quickstart` and follow
steps 1 and 2 to install LIBERO-PRO and download assets and checkpoints.
In the same environment, configure :ref:`Codex <planner-codex>` and run
``rpent-check-llm --planner codex``.

This command runs Object Swap task 2 with seed 0. RPent starts the
LIBERO-PRO, Pi0.5, and SAM3 services automatically and writes submitted
Python cells and tool calls under ``./runs/pyrua/code_policy/``. Choose a
new ``--output-dir`` for each run.

.. code-block:: bash

   rpent --robot libero --libero-type pro \
     --suite libero_object_swap --task 2 --seed 0 \
     --planner codex --reasoning-effort low \
     --policy-mode code --output-dir ./runs/pyrua

.. _pyrua-run-records:

Inspect a Run
-------------

Open ``transcript_*.json`` in the output directory. LIBERO marks the task
as successful when ``environment_success`` in that file is ``true``.

The ``code_policy/`` directory contains the Python execution records.

- ``cell_*.py`` saves the submitted code; ``cell_*.json`` saves its output,
  exceptions, and timing.
- ``calls.jsonl`` lists robot calls, results, and durations.
- ``scratch/`` holds files written by Python cells.

.. dropdown:: Example saved cell (``code_policy/cell_000001.py``)

   .. code-block:: python

      state = robo.view_env_state(step=-1)
      pos = robo.segment(prompt="alphabet soup", camera="agentview")["world_xyz"]
      result = robo.move_to(xyz=[pos[0], pos[1], pos[2] + 0.08])
      if result.get("terminated"):
          robo.finish(status="success", summary="Task completed.")

.. _pyrua-stateless:

Stateless Mode
--------------

``--policy-mode stateless`` advances PyRUA one turn at a time. Each turn RPent
rebuilds one prompt from the task, the recorded history of earlier Python
cells and top-level tool calls, and the current observation; the planner then
submits at most one Python cell. The conversation itself is not carried from
turn to turn.

``--policy-mode stateless`` supports the ``api`` and ``codex`` planners only,
and cannot be combined with ``--explore``, ``--tui``, ``--interactive``, or
``--dashboard``. Every request is rebuilt from recorded history, so a stateless
run has no interactive port for operator input; RPent rejects these combinations
while it parses the options, before any robot service starts.
Start a stateless run from the CLI. The :ref:`sandbox <pyrua-sandbox>`,
``--no-am``, ``--code-timeout-s``, and ``--code-max-calls`` work as in ``code``
mode. ``--no-images`` also omits the camera images that are otherwise attached
to each turn's observation; stateless attaches the current camera images to
every turn and exposes no on-demand image reader. A robot method that returns
images still runs inside a cell, but the planner may keep only its text result.

The Python namespace still persists across turns: variables, helper functions,
and imports remain available in the next turn. Only a cell that times out, is
cancelled, or fails with its Python worker resets the namespace. Such a reset
is recorded in the history the planner reads, so it can tell that its earlier
variables are gone. Physical actions that already happened are never rolled
back—check the robot state before continuing.

Pass ``--context-window`` to keep each rebuilt prompt inside a token budget.
RPent uses 70% of that value as the budget and counts tokens with a rough
estimate. It compacts the oldest history entries first, drops them if the
prompt is still over budget, and always keeps the latest entry in full, so a
long latest entry can exceed the budget. Without this flag, ``api`` uses the
model's context length, or 200K tokens when it is unavailable, and ``codex``
sends the full history on every turn and logs a warning once per run.

A planner that keeps replying without submitting a Python cell ends the run
after four consecutive such turns, with the stop reason ``no_code_budget``.

A stateless ``codex`` turn runs in an ephemeral thread with host skills,
memories, and web search disabled and only RPent's ``python`` tool exposed.

Because of that restriction, a robot whose motion or ``finish`` waits for an
operator answer cannot run under a stateless ``codex`` planner: the operator
tools are unreachable from the exposed ``python`` tool, so the task could
never complete. RPent refuses this combination while it assembles the planner
policy, after the robot services start and before the first turn, and names
the operator tools it found. Run such a robot with ``--planner api``, which
exposes the operator tools as top-level tools and records their arguments and
answers in the turn history, or run ``codex`` in ``code`` mode.

.. code-block:: bash

   rpent --robot libero --libero-type pro \
     --suite libero_object_swap --task 2 --seed 0 \
     --planner codex --reasoning-effort low \
     --policy-mode stateless --context-window 200000 \
     --output-dir ./runs/pyrua-stateless

A ``codex`` run writes a ``codex_*.txt`` transcript in the output directory,
with a ``.txt.stream.jsonl`` sidecar and, when the run produced a final
assistant message, a ``.txt.last`` sidecar; cell code and results stay under
``code_policy/`` as in :ref:`pyrua-run-records`.

.. _pyrua-no-am:

Run Without an Action Model
---------------------------

Pass ``--policy-mode code --no-am`` to skip starting the action model and
hide action-model tools (such as ``pi0_pick`` and ``pi0_doubled`` on LIBERO)
while keeping perception and native controls available.

``--no-am`` works across RPent simulators and real robots—follow each
backend's guide for environment, perception, operator, and safety setup:

- **Simulators**: :doc:`standard LIBERO <../simulators/libero>`, :doc:`RoboDojo <../simulators/robodojo>`,
  :doc:`RoboCasa365 <../simulators/robocasa>`, :doc:`RoboTwin <../simulators/robotwin>`,
  :doc:`RoboLab <../simulators/robolab>`, and :doc:`EFE <../simulators/efe>`.
  On LIBERO, ``--no-am`` supports standard LIBERO only (pass
  ``--libero-type standard`` or omit ``--libero-type`` with a standard suite;
  ``pro`` and ``plus`` raise an error).
- **Real robots**: :doc:`Franka <../real_world_robots/franka>`,
  :doc:`Dual Franka <../real_world_robots/dual_franka>`, and
  :doc:`YAM <../real_world_robots/yam>` all support task 0 for verifying direct
  control. Franka task 1 and Dual Franka task 1 reject ``--no-am`` at startup;
  Dual Franka task 2 remains available without an action model because its task
  instructions allow direct control; YAM tasks 1–2 start without raising an
  error under ``--no-am`` but depend on an action model to complete in practice.

The walkthrough below uses standard LIBERO as an example. If you already
installed ``robot-libero`` for LIBERO-PRO above, reuse that environment. For a
fresh setup, install ``robot-libero`` in step 1 of
:doc:`../get_started/quickstart` and configure the :ref:`sandbox <pyrua-sandbox>`,
:ref:`SAM3 <libero-sam3>`, and :ref:`Codex <planner-codex>`.

Download the standard LIBERO assets, then run Object task 0 with seed 0:

.. code-block:: bash

   libero-download-assets --skip-existing

   rpent --robot libero --libero-type standard \
     --suite libero_object --task 0 --seed 0 \
     --planner codex --reasoning-effort low \
     --policy-mode code --no-am --output-dir ./runs/pyrua-no-am

With ``--no-am``, standard LIBERO actions return state without images.
The planner calls ``view_env_state`` when it needs an image after a move.

.. _pyrua-troubleshooting:

Troubleshoot a Run
------------------

- **Python sandbox fails to start.** Check ``code_policy/worker.stderr.log`` for
  startup errors and run ``nono --version`` to confirm ``nono`` is installed
  and on ``PATH`` on the RPent host.
- **A cell times out or exceeds its call limit.** Check ``code_policy/cell_*.json``.
  The defaults are 120 seconds, including tool calls, and 100 robot calls
  per cell. Set ``--code-timeout-s`` or ``--code-max-calls`` to adjust them.
- **A stateless run ends without finishing.** With ``--record-trajectory``, read
  ``task.stop_reason`` in ``trajectories/<task_id>/task.json``; on LIBERO the same
  reason is ``termination_reason`` in ``result.json``. ``no_code_budget`` means
  the planner kept replying without submitting a Python cell. ``timeout`` means
  the run reached ``--planner-timeout-s``; without that flag ``api`` falls back
  to ``CELL_TIMEOUT_S`` and ``codex`` to ``CODEX_TIMEOUT_S`` then
  ``CELL_TIMEOUT_S``, both defaulting to 1200 seconds. A turn boundary that
  still has robot calls in flight gives up at that deadline, and the trajectory
  records the task as ``completed`` rather than ``failed``. A second
  ``python`` call within one turn is rejected, so put the whole turn's actions
  in a single cell.

If a cell times out or is cancelled, RPent stops the Python process,
clears its variables, and waits for active robot calls to end. Completed
actions still take effect. Check the robot state before continuing.

.. warning::

   A physical robot can keep moving after Python stops. Use the hardware
   emergency stop when motion must stop immediately.

LIBERO-PRO Evaluation
---------------------

With PyRUA, LIBERO-PRO recorded 668 successes in 800 episodes (83.50%). See
:doc:`Performance <../leaderboard/performance>` and
:doc:`Time & Token Costs <../leaderboard/time-token-costs>`.

.. dropdown:: Evaluation Protocol and Suite Results

   The evaluation covered Spatial, Object, Goal, and
   Long, with task and swap suites, tasks 0–9, and seeds 1–10 in each suite.
   Only the final attempt of each episode counts. The success rate uses all 800
   episodes and counts an episode as successful when LIBERO records
   ``environment_success`` as ``true`` in the transcript. Failed and incomplete
   episodes, including timeouts, count as failures.

   Mean time and mean total tokens per episode use the 795 complete final
   records, including 668 successes and 127 failures. Five episodes reached
   the episode time limit without producing complete final time and token
   records and are excluded from both means. Elapsed time excludes service startup and includes
   run cleanup. Input tokens include cached input.

   The evaluation used the API planner with DeepSeek V4.1 Flash
   (``deepseek-v4.1-flash-1017``), high reasoning effort, the frozen
   ``RLinf-Pi05-LIBERO-130-fullshot-SFT`` Pi0.5 checkpoint, and no task memory.
   Runs allowed up to 100 planner turns and used an 1800-second episode
   limit (``--planner-timeout-s 1800``).
   Each Python cell allowed 120 seconds and 100 robot tool calls.

   This record does not pin the RPent commit or Pi0.5 checkpoint revision
   required for an exact rerun.

   .. list-table:: PyRUA evaluation on LIBERO-PRO (800 cases)
      :header-rows: 1

      * - Suite
        - Success Rate (successes/cases)
        - Mean Total Tokens (input + output)
        - Mean Time (s)
        - Complete Records Excluding Timeouts
      * - Spatial Task
        - 96.00% (96/100)
        - 1,101,432.73
        - 568.99
        - 100
      * - Spatial Swap
        - 88.00% (88/100)
        - 1,589,221.57
        - 694.12
        - 97
      * - Object Task
        - 100.00% (100/100)
        - 435,436.86
        - 217.44
        - 100
      * - Object Swap
        - 98.00% (98/100)
        - 527,173.55
        - 263.90
        - 100
      * - Goal Task
        - 82.00% (82/100)
        - 1,860,923.92
        - 814.53
        - 98
      * - Goal Swap
        - 90.00% (90/100)
        - 1,951,382.73
        - 861.88
        - 100
      * - Long Task
        - 60.00% (60/100)
        - 3,345,833.40
        - 1,387.30
        - 100
      * - Long Swap
        - 54.00% (54/100)
        - 3,621,965.83
        - 1,515.42
        - 100
      * - Overall
        - 83.50% (668/800)
        - 1,804,839.68
        - 790.75
        - 795
