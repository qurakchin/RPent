# Copyright 2026 The RPent Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Policy setup shared by the CLI and Dashboard."""

from __future__ import annotations

from argparse import Namespace
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from rpent.code_policy.sandbox import nono
from rpent.prompt.code_policy import code_policy_api_reference
from rpent.robots.robot_spec import RobotSpec, RunConfig
from rpent.tools import Toolkit

POLICY_MODES = ("tools", "code", "stateless")


def is_code_policy(mode: str | None) -> bool:
    """Return whether ``mode`` executes Python code cells."""
    return mode in ("code", "stateless")


def validate_policy_options(args: Namespace, robot: RobotSpec) -> None:
    """Check policy capabilities before starting robot services."""
    if args.policy_mode == "stateless":
        planner = getattr(args, "planner", None)
        if planner not in ("api", "codex"):
            raise ValueError(
                "--policy-mode stateless is only supported for api and codex "
                f"planners, got {planner!r}"
            )
        if getattr(args, "explore", False):
            raise ValueError("--policy-mode stateless cannot be used with --explore")
        if getattr(args, "tui", False) or getattr(args, "interactive", False):
            raise ValueError(
                "--policy-mode stateless cannot be used with --tui/--interactive"
            )
        if args.dashboard:
            # Each stateless request is rebuilt from recorded history, so the
            # Dashboard's queued operator input has nowhere to reach the model.
            raise ValueError(
                "--policy-mode stateless cannot be used with --dashboard; "
                "start it from the CLI"
            )
    if is_code_policy(args.policy_mode):
        nono()
    if not args.no_am:
        return
    if not is_code_policy(args.policy_mode):
        raise ValueError("--no-am requires --policy-mode code or stateless")
    if not robot.supports_no_am:
        raise ValueError(f"--no-am is not supported for robot {robot.name!r}")


def configure_policy(config: RunConfig, args: Namespace) -> RunConfig:
    """Select the policy prompts and memory configuration."""
    if not is_code_policy(args.policy_mode):
        return config
    prompt_vars = {
        **config.prompt_vars,
        "policy_mode": "code",
        "stateless": args.policy_mode == "stateless",
        "no_am": args.no_am,
    }
    for name in ("memory_dir", "memory_inbox"):
        prompt_vars.pop(name, None)
    return replace(config, prompt_vars=prompt_vars, use_memory=False)


@contextmanager
def planner_policy(
    toolkit: Toolkit,
    args: Namespace,
    output_dir: Path,
    prompt_vars: dict[str, Any],
) -> Iterator[tuple[Toolkit, dict[str, Any]]]:
    """Lend a robot toolkit to a planner, wrapping it in Python mode if selected."""
    if not is_code_policy(args.policy_mode):
        yield toolkit, prompt_vars
        return

    if args.policy_mode == "stateless":
        from rpent.planner.stateless.policy_tools import (
            StatelessCodePolicyTools,
            reject_stateless_codex_operator_tools,
        )

        if args.planner == "codex":
            reject_stateless_codex_operator_tools(toolkit)
        policy_cls = StatelessCodePolicyTools
    else:
        from rpent.code_policy.toolkit import CodePolicyTools

        policy_cls = CodePolicyTools

    policy = policy_cls(
        toolkit,
        output_dir=output_dir,
        timeout_s=args.code_timeout_s,
        max_calls=args.code_max_calls,
        include_images=not args.no_images,
    )
    try:
        yield (
            policy,
            {
                **prompt_vars,
                "code_policy_api": code_policy_api_reference(policy.robot_tools()),
            },
        )
    finally:
        policy.close()
