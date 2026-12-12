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

"""Unit tests for stateless CLI policy validation, prompts, and planner factory."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rpent.cli import policy as cli_policy
from rpent.dashboard.events import NullDashboardEventSink
from rpent.planner import base as planner_base
from rpent.planner.api_loop import ApiAgentLoop
from rpent.planner.codex import CodexPlanner
from rpent.prompt import code_policy as code_policy_prompt
from rpent.prompt import stateless_code as stateless_code_prompt
from rpent.robots.prompt_bundle import PromptBundle
from rpent.robots.robot_spec import RunConfig
from rpent.session import EnvState
from rpent.tools import Toolkit, ToolResult, tool
from rpent.utils import logging as logging_module


def _stub_robot(*, supports_no_am: bool = True) -> Any:
    return SimpleNamespace(name="demo_robot", supports_no_am=supports_no_am)


class _OperatorRobotToolkit(Toolkit):
    """A robot whose work is gated on operator answers reached by top-level tools."""

    def __init__(self, root: Path, *, with_operator_tools: bool = True) -> None:
        super().__init__(
            dashboard_events=NullDashboardEventSink(),
            state=EnvState(root),
            memory=None,
        )
        if with_operator_tools:
            self.add_tools((self.request_scene_reset, self.request_operator_verdict))

    @tool(name="request_scene_reset")
    def request_scene_reset(self, reason: str) -> ToolResult:
        """Ask the operator to restore the scene."""
        return ToolResult(data={"reset": True, "reason": reason})

    @tool(name="request_operator_verdict")
    def request_operator_verdict(self, reason: str) -> ToolResult:
        """Ask the operator to judge the attempt."""
        return ToolResult(data={"verdict": "success", "reason": reason})


def _policy_args(policy_mode: str, planner: str) -> Namespace:
    return Namespace(
        policy_mode=policy_mode,
        planner=planner,
        code_timeout_s=10,
        code_max_calls=4,
        no_images=True,
    )


def test_policy_modes_and_is_code_policy() -> None:
    assert cli_policy.POLICY_MODES == ("tools", "code", "stateless")
    assert cli_policy.is_code_policy("tools") is False
    assert cli_policy.is_code_policy("code") is True
    assert cli_policy.is_code_policy("stateless") is True
    assert cli_policy.is_code_policy(None) is False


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
        dashboard=False,
        no_am=False,
    )

    cli_policy.validate_policy_options(args, _stub_robot())

    assert args.policy_mode == "stateless"
    assert not hasattr(args, "stateless")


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
        dashboard=False,
        no_am=False,
    )

    with pytest.raises(ValueError, match="only supported for api and codex"):
        cli_policy.validate_policy_options(args, _stub_robot())


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"explore": True}, "--explore"),
        ({"interactive": True}, "--tui/--interactive"),
        ({"tui": True}, "--tui/--interactive"),
    ],
)
def test_validate_policy_options_rejects_explore_tui_and_interactive(
    overrides: dict[str, bool], match: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_policy, "nono", lambda: "/usr/bin/nono")
    kwargs: dict[str, Any] = {
        "policy_mode": "stateless",
        "planner": "api",
        "explore": False,
        "tui": False,
        "interactive": False,
        "dashboard": False,
        "no_am": False,
        **overrides,
    }
    args = Namespace(**kwargs)

    with pytest.raises(ValueError, match=match):
        cli_policy.validate_policy_options(args, _stub_robot())


@pytest.mark.parametrize("planner", ["api", "codex"])
def test_validate_policy_options_rejects_dashboard(
    planner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stateless run has no channel for Dashboard input, so it never starts."""
    monkeypatch.setattr(cli_policy, "nono", lambda: "/usr/bin/nono")
    args = Namespace(
        policy_mode="stateless",
        planner=planner,
        explore=False,
        tui=False,
        interactive=False,
        dashboard=True,
        no_am=False,
    )

    with pytest.raises(ValueError, match="--dashboard"):
        cli_policy.validate_policy_options(args, _stub_robot())


def test_planner_policy_rejects_stateless_codex_with_operator_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stateless codex cannot reach operator tools, so it must refuse to start."""
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _OperatorRobotToolkit(tmp_path / "robot")

    with pytest.raises(ValueError, match="operator tools"):
        with cli_policy.planner_policy(
            robot, _policy_args("stateless", "codex"), tmp_path, {}
        ):
            pytest.fail("stateless codex must not lend an operator-gated toolkit")


@pytest.mark.parametrize(
    ("policy_mode", "planner", "with_operator_tools"),
    [
        ("stateless", "api", True),
        ("stateless", "codex", False),
        ("code", "codex", True),
    ],
)
def test_planner_policy_allows_operator_tools_outside_stateless_codex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy_mode: str,
    planner: str,
    with_operator_tools: bool,
) -> None:
    """The refusal is limited to stateless codex with registered operator tools."""
    monkeypatch.setattr(logging_module, "_output_dir", tmp_path)
    robot = _OperatorRobotToolkit(
        tmp_path / "robot", with_operator_tools=with_operator_tools
    )

    with cli_policy.planner_policy(
        robot, _policy_args(policy_mode, planner), tmp_path, {}
    ) as (policy_tools, _):
        exposed = {item.name for item in policy_tools.list_tools()}
        assert ("request_operator_verdict" in exposed) is with_operator_tools


def test_configure_policy_for_stateless_code_and_tools(tmp_path: Path) -> None:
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

    stateless_cfg = cli_policy.configure_policy(
        base_config, Namespace(policy_mode="stateless", no_am=False)
    )
    assert stateless_cfg.prompt_vars["policy_mode"] == "code"
    assert stateless_cfg.prompt_vars["stateless"] is True
    assert stateless_cfg.use_memory is False
    assert "memory_dir" not in stateless_cfg.prompt_vars
    assert "memory_inbox" not in stateless_cfg.prompt_vars

    code_cfg = cli_policy.configure_policy(
        base_config, Namespace(policy_mode="code", no_am=True)
    )
    assert code_cfg.prompt_vars["policy_mode"] == "code"
    assert code_cfg.prompt_vars["stateless"] is False
    assert code_cfg.prompt_vars["no_am"] is True
    assert code_cfg.use_memory is False

    tools_cfg = cli_policy.configure_policy(
        base_config, Namespace(policy_mode="tools", no_am=False)
    )
    assert tools_cfg is base_config


def test_prompt_bundle_render_selects_stateless_or_code_policy_prompt() -> None:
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


def test_build_planner_stateless_accepts_api_and_codex_and_rejects_others(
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

    codex_planner = planner_base.build_planner(
        "codex",
        output_dir=tmp_path,
        recipe_tag="demo",
        robot_name="demo_robot",
        dashboard_events=NullDashboardEventSink(),
        stateless=True,
    )
    assert isinstance(codex_planner, CodexPlanner)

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
