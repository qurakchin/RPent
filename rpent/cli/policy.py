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

import math
from argparse import Namespace
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rpent.code_policy import POLICY_MODES as POLICY_MODES
from rpent.code_policy import is_code_policy as is_code_policy
from rpent.code_policy.sandbox import nono
from rpent.planner.stateless.contracts import (
    DEFAULT_MAX_CELLS,
    DEFAULT_STATELESS_CODE_MAX_CALLS,
    DEFAULT_STATELESS_CODE_TIMEOUT_S,
)
from rpent.prompt.code_policy import code_policy_api_reference
from rpent.robots.robot_spec import RobotSpec, RunConfig
from rpent.tools import Toolkit

if TYPE_CHECKING:
    from rpent.planner.model_settings import ModelRequestOverrides

STATELESS_PLANNERS: tuple[str, ...] = ("api", "codex")

#: CLI defaults for non-stateless (``tools`` / ``code``) policy modes.
STANDARD_MODE_DEFAULTS: dict[str, object] = {
    "max_turns": 100,
    "code_timeout_s": 120.0,
    "code_max_calls": 100,
}

#: CLI defaults that ``--policy-mode stateless`` applies before parsing.
STATELESS_MODE_DEFAULTS: dict[str, object] = {
    "max_turns": DEFAULT_MAX_CELLS,
    "code_timeout_s": DEFAULT_STATELESS_CODE_TIMEOUT_S,
    "code_max_calls": DEFAULT_STATELESS_CODE_MAX_CALLS,
    "reasoning_effort": "high",
}


def resolve_codex_sandbox(explicit_value: str | None, *, policy_mode: str) -> str:
    """Resolve effective Codex sandbox without mutating CLI ``args`` in-place."""
    if explicit_value is not None:
        return explicit_value
    return "read-only" if policy_mode == "stateless" else "full-access"


def apply_policy_mode_defaults(
    task_args: Namespace,
    base_args: Namespace,
    *,
    request_overrides: Mapping[str, Any],
    explicit_cli_args: frozenset[str] | None = None,
) -> None:
    """Reconcile mode-specific defaults on ``task_args`` after per-task overrides."""
    effective_explicit_cli_args = (
        explicit_cli_args
        if explicit_cli_args is not None
        else getattr(base_args, "_explicit_cli_args", None)
    )
    if task_args.policy_mode == "stateless" and base_args.policy_mode != "stateless":
        orig_reasoning_default = "high" if base_args.planner == "api" else "none"
        for key, default_value in STATELESS_MODE_DEFAULTS.items():
            if key in request_overrides:
                continue
            if effective_explicit_cli_args is not None:
                should_apply = key not in effective_explicit_cli_args
            elif key == "reasoning_effort":
                should_apply = getattr(task_args, key, None) == orig_reasoning_default
            else:
                should_apply = getattr(
                    task_args, key, None
                ) == STANDARD_MODE_DEFAULTS.get(key)
            if should_apply:
                setattr(task_args, key, default_value)
    elif task_args.policy_mode != "stateless" and base_args.policy_mode == "stateless":
        for key, default_value in STANDARD_MODE_DEFAULTS.items():
            if key in request_overrides:
                continue
            if effective_explicit_cli_args is not None:
                should_apply = key not in effective_explicit_cli_args
            else:
                should_apply = getattr(
                    task_args, key, None
                ) == STATELESS_MODE_DEFAULTS.get(key)
            if should_apply:
                setattr(task_args, key, default_value)
        if "reasoning_effort" not in request_overrides:
            if effective_explicit_cli_args is not None:
                should_reset_reasoning = (
                    "reasoning_effort" not in effective_explicit_cli_args
                )
            else:
                should_reset_reasoning = (
                    getattr(task_args, "reasoning_effort", None)
                    == STATELESS_MODE_DEFAULTS["reasoning_effort"]
                )
            if should_reset_reasoning:
                task_args.reasoning_effort = (
                    "high" if task_args.planner == "api" else "none"
                )
    if "codex_sandbox" not in request_overrides:
        raw_sandbox = getattr(task_args, "codex_sandbox", None)
        if effective_explicit_cli_args is not None:
            explicit_sandbox = (
                raw_sandbox if "codex_sandbox" in effective_explicit_cli_args else None
            )
        else:
            explicit_sandbox = raw_sandbox
        task_args.codex_sandbox = resolve_codex_sandbox(
            explicit_sandbox, policy_mode=task_args.policy_mode
        )


def validate_model_settings(args: Namespace) -> ModelRequestOverrides | None:
    """Validate and parse ``--model-settings`` once for ``args``."""
    raw = getattr(args, "model_settings", None)
    if raw is None:
        return None
    if getattr(args, "planner", None) != "api":
        raise ValueError("--model-settings applies to --planner api only")
    from rpent.planner.model_settings import (
        parse_model_settings,
        validate_reasoning_overrides,
    )

    overrides = parse_model_settings(raw)
    validate_reasoning_overrides(
        getattr(args, "reasoning_effort", None),
        overrides,
    )
    return overrides


def validate_stateless_args(
    args: Namespace,
    *,
    model_overrides: ModelRequestOverrides | None = None,
) -> None:
    """Check stateless-only options against ``args``."""
    if args.policy_mode != "stateless":
        if model_overrides is not None and model_overrides.tool_choice is not None:
            raise ValueError(
                "--model-settings tool_choice applies to --policy-mode stateless only"
            )
        return
    planner = getattr(args, "planner", None)
    if planner not in STATELESS_PLANNERS:
        raise ValueError(
            "--policy-mode stateless is only supported for api and codex "
            f"planners, got {planner!r}"
        )
    if getattr(args, "explore", False):
        raise ValueError("--policy-mode stateless cannot be used with --explore")


def validate_policy_options(
    args: Namespace, robot: RobotSpec
) -> ModelRequestOverrides | None:
    """Check policy capabilities before starting robot services."""
    overrides = validate_model_settings(args)
    validate_stateless_args(args, model_overrides=overrides)
    planner = getattr(args, "planner", None)
    if planner == "flash" and is_code_policy(args.policy_mode):
        raise ValueError(
            f"--policy-mode {args.policy_mode} cannot be used with --planner flash"
        )
    code_timeout_s = getattr(args, "code_timeout_s", None)
    if code_timeout_s is not None and (
        isinstance(code_timeout_s, bool)
        or not isinstance(code_timeout_s, (int, float))
        or not math.isfinite(code_timeout_s)
        or code_timeout_s <= 0
    ):
        raise ValueError("--code-timeout-s must be finite and greater than 0")
    code_max_calls = getattr(args, "code_max_calls", None)
    if code_max_calls is not None and (
        isinstance(code_max_calls, bool)
        or not isinstance(code_max_calls, int)
        or code_max_calls <= 0
    ):
        raise ValueError("--code-max-calls must be greater than 0")
    planner_timeout_s = getattr(args, "planner_timeout_s", None)
    if planner_timeout_s is not None and (
        isinstance(planner_timeout_s, bool)
        or not isinstance(planner_timeout_s, (int, float))
        or not math.isfinite(planner_timeout_s)
        or planner_timeout_s <= 0
    ):
        raise ValueError("--planner-timeout-s must be finite and greater than 0")
    max_tokens = getattr(args, "max_tokens", None)
    if max_tokens is not None and (
        isinstance(max_tokens, bool)
        or not isinstance(max_tokens, int)
        or max_tokens <= 0
    ):
        raise ValueError("--max-tokens must be greater than 0")
    context_window = getattr(args, "context_window", None)
    if context_window is not None:
        if (
            isinstance(context_window, bool)
            or not isinstance(context_window, int)
            or context_window < 1
        ):
            raise ValueError("--context-window must be positive")
        if planner != "api" and not (
            planner == "codex" and args.policy_mode == "stateless"
        ):
            raise ValueError(
                "--context-window is only supported for the 'api' planner or for "
                "'codex' with --policy-mode stateless; "
                f"{planner} uses its own context configuration instead"
            )
    if is_code_policy(args.policy_mode):
        nono()
    if not getattr(args, "no_am", False):
        return overrides
    if not is_code_policy(args.policy_mode):
        raise ValueError("--no-am requires --policy-mode code or stateless")
    if not robot.supports_no_am:
        raise ValueError(f"--no-am is not supported for robot {robot.name!r}")
    return overrides


def configure_policy(config: RunConfig, args: Namespace) -> RunConfig:
    """Select the policy prompts and memory configuration."""
    if not is_code_policy(args.policy_mode):
        return config
    is_stateless = args.policy_mode == "stateless"
    prompt_vars: dict[str, Any] = {
        **config.prompt_vars,
        "policy_mode": "code",
        "stateless": is_stateless,
        "no_am": args.no_am,
    }
    if is_stateless:
        prompt_vars["execution_limits"] = {
            "timeout_s": getattr(
                args, "code_timeout_s", STATELESS_MODE_DEFAULTS["code_timeout_s"]
            ),
            "max_act_calls": getattr(
                args, "code_max_calls", STATELESS_MODE_DEFAULTS["code_max_calls"]
            ),
            "max_cells": getattr(
                args, "max_turns", STATELESS_MODE_DEFAULTS["max_turns"]
            ),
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
        from rpent.planner.stateless.policy_tools import StatelessCodePolicyTools

        policy_cls = StatelessCodePolicyTools
    else:
        from rpent.code_policy.toolkit import CodePolicyTools

        policy_cls = CodePolicyTools

    from rpent.utils.logging import scoped_output_dir

    # Toolkit.list_tools() substitutes {{output_dir}} via get_output_dir() when
    # CodePolicyTools.__init__ inspects the underlying robot toolkit. Scope
    # get_output_dir() via ContextVar so subdirectory runs stay aligned with
    # code_policy_api_reference(..., variables={"output_dir": ...}) without
    # mutating process-global logging state.
    with scoped_output_dir(output_dir):
        policy = policy_cls(
            toolkit,
            output_dir=output_dir,
            timeout_s=args.code_timeout_s,
            max_calls=args.code_max_calls,
            include_images=not args.no_images,
        )
    try:
        api_ref = code_policy_api_reference(
            policy.robot_tools(),
            variables={"output_dir": str(output_dir)},
        )
        yield (
            policy,
            {
                **prompt_vars,
                "code_policy_api": api_ref,
            },
        )
    finally:
        policy.close()
