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

"""Unit tests for stateless CLI policy validation, defaults, prompts, and planner factory."""

from __future__ import annotations

import ast
import inspect
import json
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rpent import code_policy
from rpent.cli import main as cli_main
from rpent.cli import policy as cli_policy
from rpent.dashboard.events import NullDashboardEventSink
from rpent.planner import base as planner_base
from rpent.planner.api_loop import ApiAgentLoop
from rpent.planner.codex import CodexPlanner
from rpent.planner.model_settings import ModelRequestOverrides
from rpent.prompt import code_policy as code_policy_prompt
from rpent.prompt import stateless_code as stateless_code_prompt
from rpent.robots.prompt_bundle import PromptBundle
from rpent.robots.robot_spec import RunConfig
from rpent.utils.config import get_repo_root


def _stub_robot(*, supports_no_am: bool = True) -> Any:
    return SimpleNamespace(name="demo_robot", supports_no_am=supports_no_am)


def test_is_code_policy_originates_from_rpent_code_policy_and_robot_specs_avoid_rpent_cli() -> (
    None
):
    assert (
        cli_policy.POLICY_MODES
        == code_policy.POLICY_MODES
        == ("tools", "code", "stateless")
    )
    assert cli_policy.is_code_policy is code_policy.is_code_policy
    assert code_policy.is_code_policy("tools") is False
    assert code_policy.is_code_policy("code") is True
    assert code_policy.is_code_policy("stateless") is True
    assert code_policy.is_code_policy(None) is False

    repo_root = Path(get_repo_root())
    for rel_path in (
        "robots/libero/robot_spec.py",
        "robots/robocasa/robot_spec.py",
    ):
        spec_path = repo_root / rel_path
        tree = ast.parse(spec_path.read_text(encoding="utf-8"), filename=str(spec_path))
        imported_code_policy = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("rpent.cli"), (
                        f"{rel_path} must not import {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith("rpent.cli"), (
                    f"{rel_path} must not import from {module}"
                )
                if module == "rpent.code_policy" and any(
                    alias.name == "is_code_policy" for alias in node.names
                ):
                    imported_code_policy = True
        assert imported_code_policy, (
            f"{rel_path} should import is_code_policy from rpent.code_policy"
        )


def test_stateless_mode_defaults_applied_and_overridable_via_cli_args() -> None:
    assert cli_policy.STATELESS_MODE_DEFAULTS == {
        "max_turns": 120,
        "code_timeout_s": 600.0,
        "code_max_calls": 32,
        "reasoning_effort": "high",
    }

    def _parse(argv: list[str]) -> Namespace:
        parser = cli_main._build_argparser()
        early, _ = parser.parse_known_args(argv)
        parser.set_defaults(
            reasoning_effort="high" if early.planner == "api" else "none"
        )
        if early.policy_mode == "stateless":
            parser.set_defaults(
                **cli_policy.STATELESS_MODE_DEFAULTS,
                codex_sandbox="read-only",
            )
        return parser.parse_args(argv)

    # Stateless defaults take effect (including reasoning_effort=high and codex_sandbox=read-only).
    default_args = _parse(["--planner", "codex", "--policy-mode", "stateless"])
    assert default_args.max_turns == 120
    assert default_args.code_timeout_s == 600.0
    assert default_args.code_max_calls == 32
    assert default_args.reasoning_effort == "high"
    assert default_args.codex_sandbox == "read-only"

    # Explicit CLI arguments override every stateless default.
    override_args = _parse(
        [
            "--planner",
            "codex",
            "--policy-mode",
            "stateless",
            "--max-turns",
            "45",
            "--code-timeout-s",
            "90",
            "--code-max-calls",
            "10",
            "--reasoning-effort",
            "low",
            "--codex-sandbox",
            "workspace-write",
        ]
    )
    assert override_args.max_turns == 45
    assert override_args.code_timeout_s == 90.0
    assert override_args.code_max_calls == 10
    assert override_args.reasoning_effort == "low"
    assert override_args.codex_sandbox == "workspace-write"


@pytest.mark.parametrize("planner", ["api", "codex"])
def test_validate_policy_options_accepts_api_and_codex_and_preserves_args(
    planner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_policy, "nono", lambda: "/usr/bin/nono")
    args = Namespace(
        policy_mode="stateless",
        planner=planner,
        explore=False,
        tui=False,
        interactive=False,
        no_am=False,
    )

    overrides = cli_policy.validate_policy_options(args, _stub_robot())

    assert overrides is None
    assert args.policy_mode == "stateless"
    assert not hasattr(args, "stateless")


def test_validate_policy_options_parses_and_validates_model_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_policy, "nono", lambda: "/usr/bin/nono")

    # --model-settings rejected for non-api planner.
    with pytest.raises(ValueError, match="--planner api only"):
        cli_policy.validate_policy_options(
            Namespace(
                policy_mode="stateless",
                planner="codex",
                model_settings='{"temperature": 0.2}',
                explore=False,
                tui=False,
                interactive=False,
                no_am=False,
            ),
            _stub_robot(),
        )

    # tool_choice in --model-settings rejected outside stateless mode.
    with pytest.raises(ValueError, match="--policy-mode stateless only"):
        cli_policy.validate_policy_options(
            Namespace(
                policy_mode="code",
                planner="api",
                model_settings='{"tool_choice": "auto"}',
                explore=False,
                tui=False,
                interactive=False,
                no_am=False,
            ),
            _stub_robot(),
        )

    # extra_body.reasoning_effort conflicts with --reasoning-effort high unless omitted,
    # both in stateless and non-stateless (tools / code) modes.
    for policy_mode in ("tools", "code", "stateless"):
        with pytest.raises(ValueError, match="extra_body.reasoning_effort conflicts"):
            cli_policy.validate_policy_options(
                Namespace(
                    policy_mode=policy_mode,
                    planner="api",
                    reasoning_effort="high",
                    model_settings='{"extra_body": {"reasoning_effort": "low"}}',
                    explore=False,
                    tui=False,
                    interactive=False,
                    no_am=False,
                ),
                _stub_robot(),
            )

    # Valid @file.json with tool_choice="auto" and omit_reasoning_effort=true succeeds.
    cfg_path = tmp_path / "settings.json"
    cfg_path.write_text(
        json.dumps(
            {
                "temperature": 0.1,
                "tool_choice": "auto",
                "omit_reasoning_effort": True,
                "extra_body": {"reasoning_effort": "medium"},
            }
        ),
        encoding="utf-8",
    )
    overrides = cli_policy.validate_policy_options(
        Namespace(
            policy_mode="stateless",
            planner="api",
            reasoning_effort="high",
            model_settings=f"@{cfg_path}",
            explore=False,
            tui=False,
            interactive=False,
            no_am=False,
        ),
        _stub_robot(),
    )
    assert overrides == ModelRequestOverrides(
        temperature=0.1,
        tool_choice="auto",
        omit_reasoning_effort=True,
        extra_body={"reasoning_effort": "medium"},
    )


@pytest.mark.parametrize(
    "planner", ["claude_code", "claude", "acp", "gemini_cli", "opencode", "flash", None]
)
def test_validate_policy_options_rejects_unsupported_planners(
    planner: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_policy, "nono", lambda: "/usr/bin/nono")
    args = Namespace(
        policy_mode="stateless",
        planner=planner,
        explore=False,
        tui=False,
        interactive=False,
        no_am=False,
    )

    with pytest.raises(ValueError, match="only supported for api and codex"):
        cli_policy.validate_policy_options(args, _stub_robot())


def test_validate_policy_options_rejects_explore_and_allows_dashboard_and_tui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli_policy, "nono", lambda: "/usr/bin/nono")
    explore_args = Namespace(
        policy_mode="stateless",
        planner="api",
        explore=True,
        dashboard=False,
        tui=False,
        interactive=False,
        no_am=False,
    )
    with pytest.raises(
        ValueError, match="^--policy-mode stateless cannot be used with --explore$"
    ):
        cli_policy.validate_policy_options(explore_args, _stub_robot())

    for allowed_overrides in (
        {"dashboard": True},
        {"tui": True},
        {"interactive": True},
    ):
        kwargs: dict[str, Any] = {
            "policy_mode": "stateless",
            "planner": "api",
            "explore": False,
            "dashboard": False,
            "tui": False,
            "interactive": False,
            "no_am": False,
            **allowed_overrides,
        }
        assert (
            cli_policy.validate_policy_options(Namespace(**kwargs), _stub_robot())
            is None
        )


def test_configure_policy_injects_execution_limits_and_handles_modes(
    tmp_path: Path,
) -> None:
    base_config = RunConfig(
        recipe_tag="demo",
        output_dir=tmp_path,
        prompt_vars={
            "task": "stack",
            "memory_dir": "/tmp/mem",
            "memory_inbox": "/tmp/inbox",
        },
        task_desc={"name": "stack"},
        use_memory=True,
    )

    # Stateless without explicit limit attrs falls back to STATELESS_MODE_DEFAULTS.
    stateless_default_cfg = cli_policy.configure_policy(
        base_config, Namespace(policy_mode="stateless", no_am=False)
    )
    assert stateless_default_cfg.prompt_vars["policy_mode"] == "code"
    assert stateless_default_cfg.prompt_vars["stateless"] is True
    assert stateless_default_cfg.prompt_vars["execution_limits"] == {
        "timeout_s": 600.0,
        "max_act_calls": 32,
        "max_cells": 120,
    }
    assert stateless_default_cfg.use_memory is False
    assert "memory_dir" not in stateless_default_cfg.prompt_vars
    assert "memory_inbox" not in stateless_default_cfg.prompt_vars

    # Stateless with explicit limit attrs propagates them into prompt_vars.
    stateless_custom_cfg = cli_policy.configure_policy(
        base_config,
        Namespace(
            policy_mode="stateless",
            no_am=False,
            code_timeout_s=90.0,
            code_max_calls=15,
            max_turns=40,
        ),
    )
    assert stateless_custom_cfg.prompt_vars["execution_limits"] == {
        "timeout_s": 90.0,
        "max_act_calls": 15,
        "max_cells": 40,
    }

    code_cfg = cli_policy.configure_policy(
        base_config, Namespace(policy_mode="code", no_am=True)
    )
    assert code_cfg.prompt_vars["policy_mode"] == "code"
    assert code_cfg.prompt_vars["stateless"] is False
    assert code_cfg.prompt_vars["no_am"] is True
    assert "execution_limits" not in code_cfg.prompt_vars
    assert code_cfg.use_memory is False

    tools_cfg = cli_policy.configure_policy(
        base_config, Namespace(policy_mode="tools", no_am=False)
    )
    assert tools_cfg is base_config


def test_prompt_bundle_render_selects_stateless_prompt_and_renders_execution_limits() -> (
    None
):
    bundle = PromptBundle(
        system=lambda _: "Direct tool system prompt",
        user=lambda _: "User prompt",
        code_system=lambda _: "Robot-specific guidance",
    )

    stateless_rendered = bundle.render(
        "system",
        variables={
            "policy_mode": "code",
            "stateless": True,
            "code_policy_api": "API",
            "execution_limits": {
                "timeout_s": 300.0,
                "max_act_calls": 24,
                "max_cells": 80,
            },
        },
    )
    code_rendered = bundle.render(
        "system",
        variables={
            "policy_mode": "code",
            "stateless": False,
            "code_policy_api": "API",
        },
    )

    stateless_headings = set(stateless_code_prompt.system_prompt())
    code_headings = set(code_policy_prompt.system_prompt())
    for heading in stateless_headings:
        assert heading in stateless_rendered
    for heading in stateless_headings - code_headings:
        assert heading not in code_rendered
    for heading in code_headings:
        assert heading in code_rendered
    for heading in code_headings - stateless_headings:
        assert heading not in stateless_rendered

    assert "Robot-specific guidance" in stateless_rendered
    assert "API" in stateless_rendered
    assert "API" in code_rendered

    prompt_with_limits = stateless_code_prompt.system_prompt(
        execution_limits={"timeout_s": 300.0, "max_act_calls": 24, "max_cells": 80}
    )
    limits_section = str(prompt_with_limits["Workspace and execution limits"])
    assert "300s" in limits_section
    assert "24" in limits_section
    assert "80" in limits_section


def test_build_planner_stateless_defaults_codex_sandbox_and_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        planner_base, "build_api_model", lambda model, base_url: object()
    )

    api_planner = planner_base.build_planner(
        "api",
        output_dir=tmp_path,
        recipe_tag="demo",
        robot_name="demo_robot",
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
    )
    assert isinstance(api_planner, ApiAgentLoop)

    # Codex stateless defaults: sandbox="read-only" and cwd=None (_explicit_repo_root=None).
    codex_stateless = planner_base.build_planner(
        "codex",
        output_dir=tmp_path,
        recipe_tag="demo",
        robot_name="demo_robot",
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
    )
    assert isinstance(codex_stateless, CodexPlanner)
    assert codex_stateless._sandbox == "read-only"
    assert codex_stateless._explicit_repo_root is None

    # Explicit overrides for Codex stateless still work.
    codex_override = planner_base.build_planner(
        "codex",
        output_dir=tmp_path,
        recipe_tag="demo",
        robot_name="demo_robot",
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
        codex_sandbox="workspace-write",
        cwd=tmp_path,
    )
    assert isinstance(codex_override, CodexPlanner)
    assert codex_override._sandbox == "workspace-write"
    assert codex_override._explicit_repo_root == str(tmp_path)

    # Non-stateless Codex still defaults to full-access and repo_root.
    codex_stateful = planner_base.build_planner(
        "codex",
        output_dir=tmp_path,
        recipe_tag="demo",
        robot_name="demo_robot",
        dashboard_events=NullDashboardEventSink(),
        stateless=False,
    )
    assert isinstance(codex_stateful, CodexPlanner)
    assert codex_stateful._sandbox == "full-access"
    assert codex_stateful._explicit_repo_root is not None

    for unsupported in ("claude_code", "gemini_cli", "opencode", "flash"):
        with pytest.raises(ValueError, match="only supported for api and codex"):
            planner_base.build_planner(
                unsupported,
                output_dir=tmp_path,
                recipe_tag="demo",
                robot_name="demo_robot",
                dashboard_events=NullDashboardEventSink(),
                stateless=True,
            )

    sig_params = inspect.signature(planner_base.build_planner).parameters
    assert "cwd" in sig_params
    for dead_param in ("code_timeout_s", "code_max_calls", "max_turns"):
        assert dead_param not in sig_params


def test_planner_cancellation_bind_invokes_callbacks_and_handles_precancelled() -> None:
    # Synchronous callback triggered while bound, and unregistered on exit.
    cancellation = planner_base.PlannerCancellation()
    events: list[str] = []

    with cancellation.bind(lambda: events.append("exited")):
        pass
    assert events == []

    with (
        cancellation.bind(lambda: events.append("first")),
        cancellation.bind(lambda: events.append("second")),
    ):
        cancellation.cancel()
        # Repeated cancel() is a no-op.
        cancellation.cancel()
    assert events == ["first", "second"]

    # Already-cancelled instance invokes callback immediately upon entering bind().
    immediate: list[str] = []
    with cancellation.bind(lambda: immediate.append("now")):
        assert immediate == ["now"]
    assert immediate == ["now"]


def test_cli_help_documents_stateless_defaults_and_constraints() -> None:
    parser = cli_main._build_argparser()
    help_by_opt = {
        opt: action.help or ""
        for action in parser._actions
        for opt in action.option_strings
    }
    assert "600 with --policy-mode stateless" in help_by_opt["--code-timeout-s"]
    assert "32 with --policy-mode stateless" in help_by_opt["--code-max-calls"]
    assert "120 with --policy-mode stateless" in help_by_opt["--max-turns"]
    assert "read-only with --policy-mode stateless" in help_by_opt["--codex-sandbox"]
    assert "UTF-8 bytes // 3" in help_by_opt["--context-window"]
    assert "300000" in help_by_opt["--context-window"]
    assert "high for --policy-mode stateless" in help_by_opt["--reasoning-effort"]
    assert "only accepts 'auto'" in help_by_opt["--model-settings"]


def test_planner_policy_renders_api_reference_without_init_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rpent.session import EnvState
    from rpent.tools import Toolkit, ToolResult, tool
    from rpent.utils import logging as logging_module

    class _TinyToolkit(Toolkit):
        _capture_observations = False

        def __init__(self, root: Path) -> None:
            super().__init__(
                dashboard_events=NullDashboardEventSink(),
                state=EnvState(root),
                memory=None,
            )
            self.add_tool(self.ping)

        @tool(readonly=True)
        def ping(self, path: str = "ping.txt") -> ToolResult:
            """Write to {{output_dir}}/ping.txt."""
            return ToolResult(data={"path": path})

    monkeypatch.setattr(logging_module, "_output_dir", None)
    toolkit = _TinyToolkit(tmp_path / "env")
    args = Namespace(
        policy_mode="stateless",
        code_timeout_s=30.0,
        code_max_calls=8,
        no_images=False,
    )
    with cli_policy.planner_policy(toolkit, args, tmp_path, {}) as (
        policy,
        prompt_vars,
    ):
        assert "robo.ping" in prompt_vars["code_policy_api"]
        assert str(tmp_path) in prompt_vars["code_policy_api"]
        assert policy is not toolkit


def test_cli_main_uses_native_cli_for_api_stateless_tui() -> None:
    src = inspect.getsource(cli_main.main)
    assert 'native_cli = args.tui and args.planner == "api"' in src
    assert 'args.policy_mode != "stateless"' not in src
