"""The AgentOS app: every loaded agent, their hook routes, one security key."""
from __future__ import annotations

import logging
import os
from pathlib import Path

from fastapi import FastAPI

from .loader import load_all

log = logging.getLogger("canopy_agents")


def truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def make_db(data_dir: Path):
    url = os.environ.get("AGENTS_DB_URL")
    if url:
        from agno.db.postgres import PostgresDb
        return PostgresDb(db_url=url)
    from agno.db.sqlite import SqliteDb
    data_dir.mkdir(parents=True, exist_ok=True)
    return SqliteDb(db_file=str(data_dir / "agents.db"))


def create_app() -> FastAPI:
    # AgentOS reads OS_SECURITY_KEY itself and then requires it on every route except /health,
    # hook routes included. Without it every route is open, so refuse to start unless told otherwise.
    if not os.environ.get("OS_SECURITY_KEY") and not truthy(os.environ.get("AGENTS_ALLOW_NO_KEY")):
        raise SystemExit("OS_SECURITY_KEY is not set: every route would be open. Set it, or AGENTS_ALLOW_NO_KEY=1 for a local test.")

    from agno.os import AgentOS

    agents_dir = Path(os.environ.get("AGENTS_DIR", "/agents"))
    data_dir = Path(os.environ.get("AGENTS_DATA", "/data"))
    db = make_db(data_dir)
    loaded, failed = load_all(agents_dir, data_dir / "agents", db=db)

    base = FastAPI(title="canopy-agents")
    for item in loaded:
        if item.router is not None:
            base.include_router(item.router, prefix=f"/hooks/{item.name}")

    @base.get("/v1/agents/status")
    def status() -> dict:
        return {"loaded": [i.name for i in loaded], "failed": [{"name": f.name, "error": f.error} for f in failed]}

    agent_os = AgentOS(
        id="canopy-agents",
        name="canopy-agents",
        agents=[i.agent for i in loaded],
        db=db,
        base_app=base,
        telemetry=False,
        tracing=truthy(os.environ.get("AGENTS_TRACING")),
        scheduler=truthy(os.environ.get("AGENTS_SCHEDULER")),
    )
    app = agent_os.get_app()
    app.state.canopy_agents = {"loaded": loaded, "failed": failed}
    return app
