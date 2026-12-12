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

"""Behavioral tests for ``CodexStatelessBackend`` and ``_codex_config``."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rpent.planner.stateless.backends._codex_config import (
    _codex_disabled_host_skills_override,
    _reject_host_mcp_servers,
    build_stateless_codex_config,
)
from rpent.planner.stateless.backends.codex import CodexStatelessBackend


def test_reject_host_mcp_servers_blocks_active_and_rpent_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    cwd = tmp_path / "work"
    cwd.mkdir()

    # Disabled third-party MCP server is allowed.
    (codex_home / "config.toml").write_text(
        "[mcp_servers.other]\nenabled = false\n", encoding="utf-8"
    )
    _reject_host_mcp_servers(str(cwd))

    # Active third-party MCP server is rejected with planner-codex-isolation hint.
    (codex_home / "config.toml").write_text(
        '[mcp_servers.other]\nurl = "http://127.0.0.1:9999"\n', encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="planner-codex-isolation"):
        _reject_host_mcp_servers(str(cwd))

    # Even disabled [mcp_servers.rpent] is rejected.
    (codex_home / "config.toml").write_text(
        "[mcp_servers.rpent]\nenabled = false\n", encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="mcp_servers.rpent"):
        _reject_host_mcp_servers(str(cwd))


def test_disabled_host_skills_handles_symlink_cycles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex_home"
    skills_dir = codex_home / "skills" / "demo"
    skills_dir.mkdir(parents=True)
    skill_file = skills_dir / "SKILL.md"
    skill_file.write_text("# demo\n", encoding="utf-8")
    # Create a directory symlink loop inside skills_dir.
    os.symlink(skills_dir, skills_dir / "loop_back")

    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    cwd = tmp_path / "work"
    cwd.mkdir()
    override = _codex_disabled_host_skills_override(str(cwd))
    assert override is not None
    assert str(skill_file.resolve()) in override
    assert "enabled = false" in override


def test_build_stateless_codex_config_enforces_read_only_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    cwd = tmp_path / "work"
    cwd.mkdir()

    cfg = build_stateless_codex_config(
        mcp_url="http://127.0.0.1:12345/mcp",
        base_url="https://example.invalid/v1",
        api_key="sk-test",
        cwd=str(cwd),
    )
    overrides = tuple(cfg.config_overrides or ())
    assert any("features.shell_tool=false" == o for o in overrides)
    assert any("features.skip_host_skill_discovery=true" == o for o in overrides)
    assert any("mcp_servers={rpent=" in o for o in overrides)
    assert any("stream_max_retries=0" in o for o in overrides)


def test_codex_backend_accepts_single_cell_and_interrupts_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = CodexStatelessBackend(
        model="gpt-5.3-codex",
        reasoning_effort="high",
        sandbox="read-only",
        cwd=tmp_path,
    )
    interrupted = False

    class _FakeTurn:
        id = "turn_1"

        async def interrupt(self) -> None:
            nonlocal interrupted
            interrupted = True

        async def stream(self) -> AsyncIterator[Any]:
            # Simulate MCP python submission landing before item/completed.
            receipt = backend._submission.submit("python", {"code": "x = 42\n"})
            assert receipt["accepted"] is True
            yield SimpleNamespace(
                method="thread/tokenUsage/updated",
                payload={
                    "token_usage": {
                        "total": {
                            "input_tokens": 120,
                            "cached_input_tokens": 30,
                            "output_tokens": 15,
                            "reasoning_output_tokens": 4,
                        }
                    }
                },
            )
            yield SimpleNamespace(
                method="item/completed",
                payload={
                    "item": {
                        "type": "mcpToolCall",
                        "id": "mcp_1",
                        "server": "rpent",
                        "tool": "python",
                        "status": "completed",
                        "arguments": {"code": "x = 42\n"},
                    }
                },
            )
            yield SimpleNamespace(
                method="turn/completed",
                payload={"turn": {"status": "interrupted"}},
            )

    class _FakeThread:
        id = "thread_1"

        async def turn(self, turn_input: Any, **kwargs: Any) -> _FakeTurn:
            return _FakeTurn()

    class _FakeCodex:
        async def thread_start(self, **kwargs: Any) -> _FakeThread:
            return _FakeThread()

        async def close(self) -> None:
            return None

    async def _fake_ensure(cancel_event: Any, deadline: Any, loop: Any) -> Any:
        backend._codex = _FakeCodex()
        return backend._codex

    monkeypatch.setattr(backend, "_ensure_runtime_async", _fake_ensure)

    async def _run() -> Any:
        try:
            return await backend.submit_turn(
                turn=1,
                next_cell_index=1,
                system_prompt="SYS",
                static_user_text="STATIC",
                dynamic_user_text="DYNAMIC",
                images=[],
            )
        finally:
            await backend.aclose()

    res = asyncio.run(_run())
    assert interrupted is True
    assert res.status == "completed"
    assert res.code == "x = 42\n"
    assert res.tool_call_id == "mcp_1"
    assert res.input_tokens == 120
    assert res.cached_input_tokens == 30
    assert res.output_tokens == 15
    assert res.reasoning_output_tokens == 4
    assert res.metadata["thread_id"] == "thread_1"


def test_codex_backend_capacity_retry_aborts_immediately_and_marks_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = CodexStatelessBackend(model="gpt-5.3-codex", cwd=tmp_path)

    class _FakeTurn:
        id = "turn_cap"

        async def interrupt(self) -> None:
            return None

        async def stream(self) -> AsyncIterator[Any]:
            yield SimpleNamespace(
                method="error",
                payload={
                    "will_retry": True,
                    "message": "server is overloaded, at capacity",
                },
            )

    class _FakeThread:
        id = "thread_cap"

        async def turn(self, turn_input: Any, **kwargs: Any) -> _FakeTurn:
            return _FakeTurn()

    class _FakeCodex:
        async def thread_start(self, **kwargs: Any) -> _FakeThread:
            return _FakeThread()

        async def close(self) -> None:
            return None

    async def _fake_ensure(cancel_event: Any, deadline: Any, loop: Any) -> Any:
        backend._codex = _FakeCodex()
        return backend._codex

    monkeypatch.setattr(backend, "_ensure_runtime_async", _fake_ensure)

    async def _run() -> Any:
        try:
            return await backend.submit_turn(
                turn=1,
                next_cell_index=1,
                system_prompt="SYS",
                static_user_text="S",
                dynamic_user_text="D",
                images=[],
            )
        finally:
            await backend.aclose()

    res = asyncio.run(_run())
    assert res.status == "error"
    assert res.retryable is True
    assert res.is_capacity is True
    assert backend._needs_reset is True


def test_codex_backend_adapt_system_prompt_rewrites_python_and_injects_async_protocol() -> (
    None
):
    from rpent.prompt.stateless_code import (
        CODEX_ASYNC_TOOL_PROTOCOL,
        PYTHON_TOOL_FORMAT_GUIDANCE,
    )

    backend = CodexStatelessBackend(model="gpt-5.3-codex")
    assert backend.adapt_system_prompt("") == ""

    raw = (
        "Submit one `python` or `python(code)` call per turn.\n"
        "════════════════════════════════════════\n"
        "API reference\n"
        "════════════════════════════════════════\n"
        "Keep `python` untouched here.\n"
    )
    adapted = backend.adapt_system_prompt(raw)
    head, tail = adapted.split("API reference", 1)
    assert "`tools.mcp__rpent__python`" in head
    assert "`tools.mcp__rpent__python(code)`" in head
    assert CODEX_ASYNC_TOOL_PROTOCOL in head
    assert PYTHON_TOOL_FORMAT_GUIDANCE not in adapted
    assert "Keep `python` untouched here." in tail


def test_codex_backend_read_turn_stream_skips_aclose_when_pending_next_resists_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #10: When pending __anext__() resists cancellation past grace window, skip aclose(), mark reset, and preserve result."""
    from rpent.planner.stateless.backends import codex as codex_mod

    monkeypatch.setattr(codex_mod, "_POST_INTERRUPT_TIMEOUT_S", 0.02)
    monkeypatch.setattr(codex_mod, "_STREAM_CLEANUP_GRACE_S", 0.02)

    backend = CodexStatelessBackend(model="gpt-5.3-codex", cwd=tmp_path)
    release_stuck_gen = asyncio.Event()

    class _FakeTurn:
        id = "turn_stuck_gen"

        async def interrupt(self) -> None:
            return None

        async def stream(self) -> AsyncIterator[Any]:
            receipt = backend._submission.submit("python", {"code": "x = 7\n"})
            assert receipt["accepted"] is True
            yield SimpleNamespace(
                method="item/completed",
                payload={
                    "item": {
                        "type": "mcpToolCall",
                        "id": "mcp_stuck_1",
                        "server": "rpent",
                        "tool": "python",
                        "status": "completed",
                        "arguments": {"code": "x = 7\n"},
                    }
                },
            )
            # Simulate an async generator whose __anext__() does not unwind
            # within _STREAM_CLEANUP_GRACE_S after cancellation.
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                await release_stuck_gen.wait()
                raise

    class _FakeThread:
        id = "thread_stuck"

        async def turn(self, turn_input: Any, **kwargs: Any) -> _FakeTurn:
            return _FakeTurn()

    class _FakeCodex:
        async def thread_start(self, **kwargs: Any) -> _FakeThread:
            return _FakeThread()

        async def close(self) -> None:
            return None

    async def _fake_ensure(cancel_event: Any, deadline: Any, loop: Any) -> Any:
        backend._codex = _FakeCodex()
        return backend._codex

    monkeypatch.setattr(backend, "_ensure_runtime_async", _fake_ensure)

    async def _run() -> Any:
        try:
            return await backend.submit_turn(
                turn=1,
                next_cell_index=1,
                system_prompt="SYS",
                static_user_text="S",
                dynamic_user_text="D",
                images=[],
            )
        finally:
            release_stuck_gen.set()
            await asyncio.sleep(0)
            await backend.aclose()

    res = asyncio.run(_run())
    assert res.status == "completed"
    assert res.code == "x = 7\n"
    assert res.tool_call_id == "mcp_stuck_1"
    assert backend._needs_reset is True


def test_codex_backend_attach_capture_passes_trace_root_and_aclose_finalizes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #14: attach_capture passes trace_root to config and aclose() calls finalize_codex_capture idempotently once."""
    import openai_codex

    from rpent.planner.stateless.backends import codex as codex_mod
    from rpent.planner.utils import http_mcp_server
    from rpent.session import codex_capture

    backend = CodexStatelessBackend(model="gpt-5.3-codex", cwd=tmp_path)

    # Attaching None or a state without an active task clears capture state.
    backend.attach_capture(None, "conv_0")
    assert backend._trace_root is None
    backend.attach_capture(SimpleNamespace(get_task=lambda: None), "conv_0")
    assert backend._trace_root is None

    env_state = SimpleNamespace(
        get_task=lambda: object(),
        trajectory_dir=tmp_path / "traj",
    )
    backend.attach_capture(env_state, "conv_1")
    expected_trace_root = backend._trace_root
    assert expected_trace_root is not None
    assert expected_trace_root.parent == tmp_path / "traj" / "codex"

    captured_cfg_kwargs: list[dict[str, Any]] = []

    def _fake_build_config(**kwargs: Any) -> Any:
        captured_cfg_kwargs.append(dict(kwargs))
        return SimpleNamespace(config_overrides=())

    class _FakeMcpServer:
        def __init__(self, toolkit: Any) -> None:
            self.url = "http://127.0.0.1:12345/mcp"

        def start(self) -> None:
            return None

        def stop(self) -> bool:
            return True

    class _FakeAsyncCodex:
        def __init__(self, cfg: Any) -> None:
            self.cfg = cfg

        async def close(self) -> None:
            return None

    finalized: list[tuple[Any, Path]] = []
    monkeypatch.setattr(codex_mod, "build_stateless_codex_config", _fake_build_config)
    monkeypatch.setattr(http_mcp_server, "HttpMcpServer", _FakeMcpServer)
    monkeypatch.setattr(openai_codex, "AsyncCodex", _FakeAsyncCodex)
    monkeypatch.setattr(
        codex_capture,
        "finalize_codex_capture",
        lambda state, root: finalized.append((state, root)),
    )

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        await backend._ensure_runtime_async(None, None, loop)
        await backend.aclose()
        # Second aclose() must be idempotent and NOT call finalize_codex_capture again.
        await backend.aclose()

    asyncio.run(_run())
    assert len(captured_cfg_kwargs) == 1
    assert captured_cfg_kwargs[0]["trace_root"] == expected_trace_root
    assert finalized == [(env_state, expected_trace_root)]
