"""What an agent module gets: its name, folder, state folder, settings, a model and Canopy tools."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_MODEL_BASE_URL = "https://openrouter.ai/api/v1"


def env_prefix(name: str) -> str:
    """Agent `my-agent` reads settings named MY_AGENT_*."""
    return re.sub(r"[^A-Z0-9]", "_", name.upper())


@dataclass
class AgentContext:
    name: str
    root: Path       # the folder holding agent.py (read-only mount)
    data_dir: Path   # writable state for this agent only
    db: Any = None   # the runtime's agno db, shared by all agents
    environ: dict[str, str] = field(default_factory=lambda: dict(os.environ))

    def setting(self, key: str, default: str | None = None) -> str | None:
        """<NAME>_<KEY> from the environment, e.g. ctx.setting("MODEL") reads WILLOW_MODEL."""
        return self.environ.get(f"{env_prefix(self.name)}_{key}", default)

    def require(self, key: str) -> str:
        value = self.setting(key)
        if not value:
            raise RuntimeError(f"agent {self.name}: {env_prefix(self.name)}_{key} is not set")
        return value

    def model(self, id: str | None = None, **kwargs: Any):
        """An OpenAI-compatible chat model. OpenRouter unless AGENTS_MODEL_BASE_URL says otherwise.

        Key: <NAME>_MODEL_API_KEY, else AGENTS_MODEL_API_KEY. Model id: the argument, else <NAME>_MODEL,
        else AGENTS_DEFAULT_MODEL.
        """
        from agno.models.openrouter import OpenRouter

        model_id = id or self.setting("MODEL") or self.environ.get("AGENTS_DEFAULT_MODEL")
        if not model_id:
            raise RuntimeError(f"agent {self.name}: no model (set {env_prefix(self.name)}_MODEL or AGENTS_DEFAULT_MODEL)")
        api_key = self.setting("MODEL_API_KEY") or self.environ.get("AGENTS_MODEL_API_KEY")
        if not api_key:
            raise RuntimeError(f"agent {self.name}: no model key (set {env_prefix(self.name)}_MODEL_API_KEY)")
        base_url = self.environ.get("AGENTS_MODEL_BASE_URL") or DEFAULT_MODEL_BASE_URL
        return OpenRouter(id=model_id, api_key=api_key, base_url=base_url, **kwargs)

    def canopy_group(self) -> str:
        """The agent's gateway group: <NAME>_CANOPY_GROUP, else agent_<name> (hyphens become underscores)."""
        return self.setting("CANOPY_GROUP") or "agent_" + self.name.replace("-", "_")

    def canopy_url(self) -> str:
        """<NAME>_CANOPY_MCP_URL, else AGENTS_CANOPY_MCP_URL with {group} replaced by the agent's group."""
        url = self.setting("CANOPY_MCP_URL") or self.environ.get("AGENTS_CANOPY_MCP_URL")
        if not url:
            raise RuntimeError(f"agent {self.name}: set AGENTS_CANOPY_MCP_URL or {env_prefix(self.name)}_CANOPY_MCP_URL")
        return url.replace("{group}", self.canopy_group())

    def canopy_tools(self, **kwargs: Any):
        """Canopy MCP for this agent's own group, so it sees only that group's tools.

        Sends <NAME>_CANOPY_TOKEN as a bearer token when set (needed when the gateway requires auth).
        """
        from agno.tools.mcp import MCPTools

        token = self.setting("CANOPY_TOKEN")
        headers = {"Authorization": f"Bearer {token}"} if token else None
        kwargs.setdefault("timeout_seconds", 30)
        return MCPTools(transport="streamable-http", url=self.canopy_url(), headers=headers, **kwargs)
