"""Find agent modules under AGENTS_DIR and load them.

Each subfolder of AGENTS_DIR is one agent, named after the folder. Its code is `agent.py`, either at the top
of the folder or in `agent/` (so an agent's own repo can be mounted whole). The folder holding agent.py is
imported as a package, so the module can use relative imports for its other files.

agent.py provides:
    build(ctx) -> agno Agent                    required
    router(ctx, agent) -> fastapi.APIRouter     optional, mounted at /hooks/<name>
"""
from __future__ import annotations

import importlib
import importlib.util
import logging
import re
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .context import AgentContext

log = logging.getLogger("canopy_agents")
NAME = re.compile(r"^[a-z][a-z0-9-]{0,39}$")


@dataclass
class Loaded:
    name: str
    agent: Any
    router: Any | None


@dataclass
class Failed:
    name: str
    error: str


def find_code(folder: Path) -> Path | None:
    for candidate in (folder / "agent.py", folder / "agent" / "agent.py"):
        if candidate.is_file():
            return candidate
    return None


def import_agent(name: str, code: Path) -> types.ModuleType:
    pkg_name = "canopy_agent_" + name.replace("-", "_")
    pkg_dir = code.parent
    init = pkg_dir / "__init__.py"
    if init.is_file():
        spec = importlib.util.spec_from_file_location(pkg_name, init, submodule_search_locations=[str(pkg_dir)])
        pkg = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = pkg
        spec.loader.exec_module(pkg)
    else:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(pkg_dir)]
        sys.modules[pkg_name] = pkg
    return importlib.import_module(f"{pkg_name}.agent")


def load_all(agents_dir: Path, data_dir: Path, db: Any = None,
             make_context: Callable[..., AgentContext] = AgentContext) -> tuple[list[Loaded], list[Failed]]:
    """Load every agent. One broken agent is logged and skipped; it never stops the others."""
    loaded: list[Loaded] = []
    failed: list[Failed] = []
    if not agents_dir.is_dir():
        log.warning("agents folder %s does not exist; no agents loaded", agents_dir)
        return loaded, failed
    for folder in sorted(p for p in agents_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
        name = folder.name
        if not NAME.match(name):
            failed.append(Failed(name, "folder name must be lowercase letters, digits and hyphens"))
            continue
        code = find_code(folder)
        if code is None:
            continue  # not an agent folder
        try:
            module = import_agent(name, code)
            state = data_dir / name
            state.mkdir(parents=True, exist_ok=True)
            ctx = make_context(name=name, root=code.parent, data_dir=state, db=db)
            agent = module.build(ctx)
            if getattr(agent, "id", None) in (None, ""):
                agent.id = name
            if getattr(agent, "db", None) is None and db is not None:
                agent.db = db
            router = module.router(ctx, agent) if hasattr(module, "router") else None
            loaded.append(Loaded(name, agent, router))
            log.info("loaded agent %s from %s", name, code)
        except Exception as exc:  # noqa: BLE001 - report and carry on
            log.exception("agent %s failed to load", name)
            failed.append(Failed(name, f"{type(exc).__name__}: {exc}"))
    return loaded, failed
