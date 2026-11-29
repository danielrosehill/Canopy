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

    def canopy_tools(self, **kwargs: Any):
        """Canopy's MCP endpoint with this agent's own token (<NAME>_CANOPY_TOKEN), so it sees only its group."""
        from agno.tools.mcp import MCPTools

        url = self.environ.get("AGENTS_CANOPY_MCP_URL")
        if not url:
            raise RuntimeError("AGENTS_CANOPY_MCP_URL is not set")
        token = self.require("CANOPY_TOKEN")
        kwargs.setdefault("timeout_seconds", 30)
        return MCPTools(transport="streamable-http", url=url, headers={"Authorization": f"Bearer {token}"}, **kwargs)
