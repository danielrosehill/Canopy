"""Resource use per component, for `GET /v1/status` (docs/components.md, "Resource use").

Docker is read through a read-only socket proxy (the `resources` component: compose service `docker-proxy`,
CONTAINERS and INFO only), never the raw socket. Only containers of this compose project count. Each is
grouped by its compose service label, then by the component definition that lists that service. A
service no component claims goes under `unclaimed`: an overlay's own services land there unless a
`local` component claims them.

Memory follows `docker stats`: usage minus inactive file cache. CPU is the percentage of one core, summed,
as `docker stats` shows it. Reports are cached for CANOPY_RESOURCES_TTL seconds (default 30), because
one stats read per container takes about a second.
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx

DOCKER_URL = os.environ.get("CANOPY_DOCKER_URL", "http://docker-proxy:2375")
SHIPPED_DIR = Path(os.environ.get("CANOPY_COMPONENTS_DIR", "/app/components"))
LOCAL_DIR = Path(os.environ.get("CANOPY_LOCAL_COMPONENTS_DIR", "/agent-data/components"))
TTL = float(os.environ.get("CANOPY_RESOURCES_TTL", "30"))
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
MB = 1024 * 1024


def load_definitions(shipped: Path = SHIPPED_DIR, local: Path = LOCAL_DIR) -> tuple[dict[str, str], list[str]]:
    """service -> component name, plus problems found. Same rules as `canopy components list`: a local
    definition must be tier local and may not reuse a shipped name. A bad file is reported, not fatal."""
    owner: dict[str, str] = {}
    names: set[str] = set()
    problems: list[str] = []
    for root, is_local in ((shipped, False), (local, True)):
        for f in sorted(root.glob("*/component.json")) if root.is_dir() else []:
            try:
                c = json.loads(f.read_text())
            except (OSError, ValueError) as e:
                problems.append(f"{f.parent.name}: {e}")
                continue
            name = c.get("name") or f.parent.name
            if is_local and (c.get("tier", "local") != "local" or name in names):
                problems.append(f"{name}: a local component must be tier local and not reuse a shipped name")
                continue
            names.add(name)
            for s in c.get("services", []):
                owner.setdefault(s, name)
    return owner, problems


def memory_mb(stats: dict) -> float:
    m = stats.get("memory_stats") or {}
    usage = m.get("usage") or 0
    detail = m.get("stats") or {}
    cache = detail.get("inactive_file", detail.get("total_inactive_file", 0))   # cgroup v2, then v1
    return max(usage - cache, 0) / MB


def cpu_pct(stats: dict) -> float:
    cpu, pre = stats.get("cpu_stats") or {}, stats.get("precpu_stats") or {}
    used = (cpu.get("cpu_usage") or {}).get("total_usage", 0) - (pre.get("cpu_usage") or {}).get("total_usage", 0)
    system = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
    cores = cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
    return used / system * cores * 100 if used > 0 and system > 0 else 0.0


class Resources:
    def __init__(self, get: Callable[[str], object] | None = None, project: str | None = None,
                 definitions: Callable[[], tuple[dict[str, str], list[str]]] = load_definitions,
                 ttl: float = TTL, clock: Callable[[], float] = time.monotonic):
        self._get = get or self._http_get
        self._project = project or os.environ.get("CANOPY_COMPOSE_PROJECT") or None
        self._definitions = definitions
        self._ttl, self._clock = ttl, clock
        self._lock = threading.Lock()
        self._cached: tuple[float, dict] | None = None
        self._http: httpx.Client | None = None

    def _http_get(self, path: str) -> object:
        if self._http is None:
            self._http = httpx.Client(base_url=DOCKER_URL, timeout=10)
        r = self._http.get(path)
        r.raise_for_status()
        return r.json()

    def docker_get(self, path: str) -> object:
        """A read through the proxy, shared with the registry (src/canopy/lifecycle.py)."""
        return self._get(path)

    def project(self) -> str:
        """This stack's compose project: set, or read from this container's own labels (its hostname is
        its container ID), since `docker compose -p` can rename it."""
        if not self._project:
            me = self._get(f"/containers/{socket.gethostname()}/json")
            self._project = me["Config"]["Labels"][PROJECT_LABEL]
        return self._project

    def report(self) -> dict:
        with self._lock:
            now = self._clock()
            if self._cached and now - self._cached[0] < self._ttl:
                return self._cached[1]
            try:
                out = self._measure()
            except httpx.ConnectError as e:
                out = {"ok": True, "enabled": False,
                       "reason": f"no Docker socket proxy at {DOCKER_URL} (component `resources` off?): {e}"[:300]}
            except Exception as e:  # noqa: BLE001 - resource use must never break /v1/status
                out = {"ok": False, "enabled": True, "error": str(e)[:300]}
            self._cached = (now, out)
            return out

    def _measure(self) -> dict:
        project = self.project()
        containers = [c for c in self._get("/containers/json")
                      if (c.get("Labels") or {}).get(PROJECT_LABEL) == project]

        def stats(c: dict) -> tuple[dict, dict]:
            return c, self._get(f"/containers/{c['Id']}/stats?stream=false")

        with ThreadPoolExecutor(min(8, max(len(containers), 1))) as pool:
            measured = list(pool.map(stats, containers))
        owner, problems = self._definitions()
        components: dict[str, dict] = {}
        unclaimed: dict[str, float] = {}
        total_mem = total_cpu = 0.0
        for c, s in measured:
            service = (c.get("Labels") or {}).get(SERVICE_LABEL) or c["Names"][0].lstrip("/")
            mem, cpu = memory_mb(s), cpu_pct(s)
            total_mem += mem
            total_cpu += cpu
            name = owner.get(service)
            if name:
                entry = components.setdefault(name, {"mem_mb": 0.0, "services": {}})
                entry["mem_mb"] += mem
                entry["services"][service] = entry["services"].get(service, 0.0) + mem
            else:
                unclaimed[service] = unclaimed.get(service, 0.0) + mem
        info = self._get("/info")
        out = {
            "ok": True, "enabled": True, "project": project,
            "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "total": {"mem_mb": round(total_mem), "cpu_pct": round(total_cpu, 1),
                      "host_mem_mb": round((info.get("MemTotal") or 0) / MB)},
            "components": {n: {"mem_mb": round(e["mem_mb"]),
                               "services": {s: round(m) for s, m in sorted(e["services"].items())}}
                           for n, e in sorted(components.items())},
            "unclaimed": {s: round(m) for s, m in sorted(unclaimed.items())},
        }
        if problems:
            out["definition_problems"] = problems
        return out
