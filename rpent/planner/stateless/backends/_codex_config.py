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

"""Startup configuration and isolation overrides for ``CodexStatelessBackend``."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]

from rpent.planner.stateless.contracts import PYTHON_TOOL_NAME

# Client-side Codex capabilities disabled in stateless mode so only the
# single-cell MCP submission tool is available to the model.
CODEX_STATELESS_DISABLED_FEATURES: tuple[str, ...] = (
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "multi_agent",
    "hooks",
    "browser_use",
    "browser_use_external",
    "browser_use_full_cdp_access",
    "computer_use",
    "image_generation",
    "code_mode",
    "goals",
    "sleep_tool",
    "skill_search",
    "skill_mcp_dependency_install",
    "view_image",
    "tool_suggest",
    "remote_plugin",
    "workspace_dependencies",
)

_CODEX_STATELESS_OVERRIDES: tuple[str, ...] = (
    *(f"features.{feature}=false" for feature in CODEX_STATELESS_DISABLED_FEATURES),
    "features.skip_host_skill_discovery=true",
    # Codex requires its local host even for direct MCP tools; disabling it hides
    # the rpent python tool as well. Shell, browser, and file tools remain off.
    "features.code_mode_host=true",
    "memories.use_memories=false",
    "memories.generate_memories=false",
    'developer_instructions=""',
    "tools.view_image=false",
    'web_search="disabled"',
)


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()


def _reject_host_mcp_servers(cwd: str) -> None:
    """Reject host or project Codex configs that declare active ``mcp_servers``."""
    cwd_path = Path(cwd).resolve()
    candidates = (
        _codex_home() / "config.toml",
        *(p / ".codex/config.toml" for p in (cwd_path, *cwd_path.parents)),
        Path("/etc/codex/config.toml"),
        Path("/etc/codex/managed_config.toml"),
    )
    hint = (
        "remove conflicting entries or use a separate CODEX_HOME "
        "(see docs: planner-codex-isolation)."
    )
    for path in dict.fromkeys(candidates):
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise RuntimeError(
                f"Cannot verify Codex MCP isolation in {path}: {exc}; {hint}"
            ) from exc
        servers = data.get("mcp_servers")
        if servers is not None and not isinstance(servers, dict):
            raise RuntimeError(f"Unexpected mcp_servers entry in {path}; {hint}")
        if isinstance(servers, dict) and "rpent" in servers:
            raise RuntimeError(
                f"Codex stateless mode refuses to start: {path} declares "
                f"[mcp_servers.rpent] (even when disabled, it overrides RPent's "
                f"submission server); {hint}"
            )
        active = sorted(
            str(k)
            for k, v in (servers or {}).items()
            if not (isinstance(v, dict) and v.get("enabled") is False)
        )
        if active:
            raise RuntimeError(
                f"Codex stateless mode refuses to start: {path} configures extra "
                f"mcp_servers ({', '.join(active)}) merged with RPent's override; {hint}"
            )


def _codex_mcp_isolation_override(
    mcp_url: str, *, submission_tool: str = PYTHON_TOOL_NAME
) -> str:
    """Register RPent's ``rpent`` MCP server override (merged with host config)."""
    return (
        f"mcp_servers={{rpent={{url={json.dumps(mcp_url)},"
        f"enabled_tools=[{json.dumps(submission_tool)}],"
        f'required=true,default_tools_approval_mode="approve",'
        f'tools={{{submission_tool}={{approval_mode="approve",output_token_limit=30000}}}}}}}}'
    )


def _walk_skills_no_cycles(root: Path) -> set[Path]:
    """Walk ``root`` following symlinks while guarding against directory cycles."""
    found: set[Path] = set()
    visited_dirs: set[tuple[int, int]] = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
        try:
            st = os.stat(dirpath)
        except OSError:
            dirnames[:] = []
            continue
        dir_key = (st.st_dev, st.st_ino)
        if dir_key in visited_dirs:
            dirnames[:] = []
            continue
        visited_dirs.add(dir_key)
        if "SKILL.md" in filenames:
            try:
                resolved = (Path(dirpath) / "SKILL.md").resolve()
                if resolved.is_file():
                    found.add(resolved)
            except OSError:
                pass
    return found


def _codex_disabled_host_skills_override(cwd: str) -> str | None:
    """Build a ``skills.config=[...]`` override disabling host ``SKILL.md`` files."""
    roots = (
        _codex_home() / "skills",
        Path.home() / ".agents/skills",
        Path(cwd) / ".agents/skills",
    )
    seen: set[Path] = set()
    for root in roots:
        try:
            is_dir = root.is_dir()
        except OSError:
            continue
        if is_dir:
            seen.update(_walk_skills_no_cycles(root))
    if not seen:
        return None
    entries = [
        f"{{ path = {json.dumps(str(p), ensure_ascii=False)}, enabled = false }}"
        for p in sorted(seen)
    ]
    return f"skills.config=[{', '.join(entries)}]"


def build_stateless_codex_config(
    *,
    mcp_url: str,
    base_url: str | None,
    api_key: str | None,
    cwd: str,
    sandbox: str = "read-only",
    trace_root: Path | None = None,
) -> Any:
    """Build an isolated ``openai_codex.CodexConfig`` for stateless turns."""
    from rpent.planner._codex_shared import PROVIDER_ID, build_codex_config

    _reject_host_mcp_servers(cwd)
    base_cfg = build_codex_config(
        mcp_url=None,
        base_url=base_url,
        api_key=api_key,
        cwd=cwd,
        sandbox=sandbox,
        trace_root=trace_root,
        include_disabled_skills=False,
    )
    skills = _codex_disabled_host_skills_override(cwd)
    extra = [*_CODEX_STATELESS_OVERRIDES, _codex_mcp_isolation_override(mcp_url)]
    if skills:
        extra.append(skills)
    if base_url:
        extra.extend(
            (
                f"model_providers.{PROVIDER_ID}.stream_max_retries=0",
                f"model_providers.{PROVIDER_ID}.request_max_retries=0",
            )
        )
    existing = tuple(base_cfg.config_overrides or ())
    return replace(base_cfg, config_overrides=(*existing, *extra))
