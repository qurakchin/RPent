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

"""Dashboard startup memory requirements before shared robot services."""

import argparse
from types import SimpleNamespace

import pytest

from rpent.cli import dashboard
from rpent.cli.main import _build_argparser
from rpent.dashboard.server import DashboardServer
from rpent.dashboard.state import DashboardState
from rpent.memory import MemoryManager


@pytest.mark.parametrize(
    ("robot", "profile", "sync_before_shared", "explicit_repo"),
    [
        ("robocasa", "hf", True, False),
        ("robocasa", "hf", True, True),
        ("robotwin", "hf", True, False),
        ("robotwin", "hf", True, True),
        ("robocasa", "local", False, False),
        ("libero", "hf", False, False),
        ("libero", "local", False, False),
        ("dual_franka", "local", False, False),
    ],
)
@pytest.mark.parametrize("planner", ["api", "claude_code", "codex"])
def test_shared_runtime_gets_memory_before_startup(
    robot, profile, sync_before_shared, planner, tmp_path, monkeypatch, explicit_repo
):
    root = tmp_path / "memory" / robot
    events = []

    def sync(manager, *, remote_repo):
        assert manager.root == root
        assert remote_repo == "test/memory"
        global_file = root / "global" / "GLOBAL_MEMORY.md"
        global_file.parent.mkdir(parents=True)
        global_file.write_text("Live task observations take precedence.")
        events.append("sync")
        return root

    def init_runtime(args, output_dir, state, components):
        assert components == {"vla"}
        if sync_before_shared:
            assert (root / "global" / "GLOBAL_MEMORY.md").is_file()
        events.append("shared-runtime")
        return [], {}

    def start(server):
        # Exercise actual session orchestration, then exit after service startup.
        server._state.request_shutdown()
        return "http://127.0.0.1:12345"

    def fail_session(state, error):
        pytest.fail(f"Shared service startup failed: {error}")

    monkeypatch.setattr(dashboard, "get_memory_dir", lambda name: root)
    monkeypatch.setattr(MemoryManager, "sync", sync)
    if explicit_repo:
        from rpent.memory import source

        def prepare(source_url, name):
            assert name == robot and source_url == "team/memory@release"
            sync(MemoryManager(root), remote_repo="test/memory")
            return root

        monkeypatch.setattr(source, "prepare_explicit_source", prepare)
    monkeypatch.setattr(DashboardServer, "start", start)
    monkeypatch.setattr(DashboardState, "fail_session", fail_session)
    spec = SimpleNamespace(
        name=robot,
        is_real_robot=robot == "dual_franka",
        supports_human_interactive_exploration=robot == "dual_franka",
        memory_repo_id="test/memory",
        prepare_memory=(lambda args, config: None) if robot == "libero" else None,
        resolve_dashboard=lambda args: {
            "task": {
                "command": "/rpent-task",
                "usage": "/rpent-task <seed>",
                "fields": ({"name": "seed", "kind": "integer", "minimum": 0},),
                "display": "seed {seed}",
                "output_slug": "s{seed}",
            },
            "runtime_components": ({"name": "vla", "scope": "shared"},),
            "primitives": (),
        },
        init_runtime=init_runtime,
    )
    args = _build_argparser().parse_args(
        [
            "--robot",
            robot,
            "--dashboard",
            "--planner",
            planner,
            "--model",
            "test",
            "--memory-profile",
            profile,
            "--output-dir",
            str(tmp_path / "run"),
        ]
    )
    if explicit_repo:
        args.memory_repo = "team/memory@release"
    assert (
        dashboard.run_dashboard_session(args, spec, parser=argparse.ArgumentParser())
        == 0
    )
    assert events == (["sync"] if sync_before_shared else []) + ["shared-runtime"]
    if explicit_repo:
        assert args.memory_dir == str(root)


def test_dashboard_switch_from_stateless_to_standard_resets_defaults_without_leak(
    tmp_path, monkeypatch
):
    from pathlib import Path

    from rpent.cli import policy as cli_policy
    from rpent.dashboard.events import NullDashboardEventSink
    from rpent.planner.base import PlannerResult
    from rpent.robots.prompt_bundle import PromptBundle
    from rpent.robots.robot_spec import RunConfig
    from rpent.session import EnvState
    from rpent.tools import Toolkit

    monkeypatch.setattr(cli_policy, "nono", lambda: "/usr/bin/nono")
    monkeypatch.setattr(dashboard, "init_output_dir", lambda path, **kwargs: path)

    captured_build = []
    captured_solve = []

    class _FakePlanner:
        def solve(self, **kwargs):
            captured_solve.append(dict(kwargs))
            return PlannerResult(
                finish_result={"status": "success", "summary": "done"},
                stop_reason="finish",
            )

    def _fake_build_planner(planner_type, **kwargs):
        captured_build.append({"planner_type": planner_type, **kwargs})
        return _FakePlanner()

    class _StubToolkit(Toolkit):
        _capture_observations = False

        def __init__(self, root: Path) -> None:
            super().__init__(
                dashboard_events=NullDashboardEventSink(),
                state=EnvState(root),
                memory=None,
            )

    monkeypatch.setattr(dashboard, "build_planner", _fake_build_planner)
    monkeypatch.setattr(
        dashboard,
        "get_toolkit",
        lambda *args, **kwargs: _StubToolkit(tmp_path / "env"),
    )

    spec = SimpleNamespace(
        name="demo_robot",
        is_real_robot=False,
        supports_exploration=False,
        supports_human_interactive_exploration=False,
        supports_no_am=False,
        prompts=PromptBundle(
            system=lambda _: "sys",
            user=lambda _: "user",
            code_system=lambda _: "code_sys",
        ),
        prepare_prompt_vars=None,
        finalize_run=None,
        parse_config=lambda a: RunConfig(
            recipe_tag="demo",
            output_dir=Path(a.output_dir),
            prompt_vars={},
            task_desc={},
            use_memory=False,
        ),
        init_runtime=lambda *args, **kwargs: ([], {}),
    )
    state = SimpleNamespace(
        task_replacement_requested=False,
        task_finalization_cancelled=False,
        session_state="running",
        operator_verdict=None,
        operator=None,
        emit=lambda event: None,
        bind_toolkit=lambda tk: None,
        unbind_toolkit=lambda tk: None,
    )

    # Dashboard started with --policy-mode stateless, no explicit --codex-sandbox (None).
    base_args = argparse.Namespace(
        robot_name="demo_robot",
        planner="codex",
        policy_mode="stateless",
        explore=False,
        no_am=False,
        no_images=True,
        code_timeout_s=600.0,
        code_max_calls=32,
        max_turns=120,
        max_tokens=1024,
        context_window=None,
        planner_timeout_s=None,
        reasoning_effort="high",
        codex_sandbox=None,
        claude_code_max_budget_usd=None,
        base_url=None,
        model=None,
        verbose=False,
        record_trajectory=False,
        shared_mcp_servers=(),
    )

    # Single task switching back to 'code' must restore standard defaults and full-access sandbox.
    claimed_code = SimpleNamespace(
        number=1,
        request={"policy_mode": "code"},
        output_dir=tmp_path / "switch_to_code",
    )
    dashboard._run_dashboard_task(
        args=base_args,
        robot_spec=spec,
        state=state,
        claimed=claimed_code,
        shared_runtime_kwargs={},
        unique_components=set(),
        session_root=tmp_path,
    )
    assert captured_build[-1]["stateless"] is False
    assert captured_build[-1]["codex_sandbox"] == "full-access"
    assert captured_build[-1]["reasoning_effort"] == "none"
    assert captured_solve[-1]["max_turns"] == 100

    # Explicit CLI --codex-sandbox workspace-write is preserved across mode switch.
    base_args_explicit = argparse.Namespace(**vars(base_args))
    base_args_explicit.codex_sandbox = "workspace-write"
    claimed_tools = SimpleNamespace(
        number=2,
        request={"policy_mode": "tools"},
        output_dir=tmp_path / "switch_to_tools_explicit",
    )
    monkeypatch.setattr(
        "rpent.memory.loading.prepare_run_memory", lambda *args, **kwargs: None
    )
    dashboard._run_dashboard_task(
        args=base_args_explicit,
        robot_spec=spec,
        state=state,
        claimed=claimed_tools,
        shared_runtime_kwargs={},
        unique_components=set(),
        session_root=tmp_path,
    )
    assert captured_build[-1]["codex_sandbox"] == "workspace-write"
    assert captured_build[-1]["reasoning_effort"] == "none"
    assert captured_solve[-1]["max_turns"] == 100
