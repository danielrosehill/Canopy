"""MCP server registry and ownership (docs/mcp-lifecycle.md), step 1: read-only.

Each `servers.json` entry may carry a `runtime` block saying how the server runs and whether Canopy may
start and stop it. This module validates those blocks and reports, per entry, whether Canopy *would* own
it: a `container` entry is owned only when its compose service's container carries both
`canopy.instance=<this instance>` and `canopy.server=<entry name>`. Nothing here starts or stops anything.

Docker is read through the same read-only socket proxy as resource use (component `resources`).
"""
from __future__ import annotations

import os
import re
from typing import Callable

RUNTIME_KEY = "runtime"   # Canopy's own, never sent to the gateway
KINDS = ("container", "stdio", "remote")
LIFECYCLES = ("always", "on_demand", "manual")
DEFAULTS = {"lifecycle": "always", "idle_minutes": 15, "start_timeout_sec": 60}
INSTANCE_LABEL = "canopy.instance"
SERVER_LABEL = "canopy.server"
SERVICE_LABEL = "com.docker.compose.service"
_SERVICE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
FIELDS = ("kind", "service", "lifecycle", "idle_minutes", "start_timeout_sec")


def runtime_of(server: dict) -> dict | None:
    """The entry's runtime with defaults filled in, or None when it has none (then it is `always`,
    as before runtime blocks existed)."""
    rt = server.get(RUNTIME_KEY)
    return {**DEFAULTS, **rt} if isinstance(rt, dict) else None


def runtime_problems(server: dict) -> list[str]:
    name = server.get("name")
    if RUNTIME_KEY not in server:
        return []
    rt = server[RUNTIME_KEY]
    if not isinstance(rt, dict):
        return [f"{name}: `runtime` must be an object"]
    out = []
    if unknown := set(rt) - set(FIELDS):
        out.append(f"{name}: runtime: unknown fields {sorted(unknown)}")
    kind = rt.get("kind")
    if kind not in KINDS:
        out.append(f"{name}: runtime.kind is one of {', '.join(KINDS)}")
    if kind == "container" and not (isinstance(rt.get("service"), str) and _SERVICE.fullmatch(rt["service"])):
        out.append(f"{name}: runtime.service names the compose service (kind container)")
    if kind != "container" and "service" in rt:
        out.append(f"{name}: runtime.service is for kind container only")
    lifecycle = rt.get("lifecycle", DEFAULTS["lifecycle"])
    if lifecycle not in LIFECYCLES:
        out.append(f"{name}: runtime.lifecycle is one of {', '.join(LIFECYCLES)}")
    elif lifecycle == "on_demand" and kind != "container":
        out.append(f"{name}: runtime.lifecycle on_demand needs kind container (stdio is not built yet)")
    for key in ("idle_minutes", "start_timeout_sec"):
        v = rt.get(key, DEFAULTS[key])
        if not (isinstance(v, int) and not isinstance(v, bool) and v > 0):
            out.append(f"{name}: runtime.{key} must be a whole number above 0")
    return out


def instance_id(project: str) -> str:
    return os.environ.get("CANOPY_INSTANCE") or project


def ownership(server: dict, containers: list[dict], instance: str) -> dict:
    """One row: the entry's runtime, its container's state, and whether Canopy owns it (and why not)."""
    name = server["name"]
    rt = runtime_of(server)
    row = {"name": name, "kind": rt.get("kind") if rt else None,
           "lifecycle": rt["lifecycle"] if rt else "always", "service": rt.get("service") if rt else None,
           "state": None, "owned": False, "why_not": None}
    if rt is None:
        row["why_not"] = "no runtime block"
        return row
    if runtime_problems(server):
        row["why_not"] = "runtime is invalid (see problems)"
        return row
    if rt["kind"] != "container":
        row["why_not"] = f"kind {rt['kind']}: nothing to start or stop"
        return row
    mine = [c for c in containers if (c.get("Labels") or {}).get(SERVICE_LABEL) == rt["service"]]
    if not mine:
        row["why_not"] = f"no container for service {rt['service']}"
        return row
    labels = mine[0].get("Labels") or {}
    row["state"] = mine[0].get("State")
    if len(mine) > 1:
        row["why_not"] = f"{len(mine)} containers for service {rt['service']}: one is expected"
    elif INSTANCE_LABEL not in labels or SERVER_LABEL not in labels:
        row["why_not"] = f"container lacks the labels {INSTANCE_LABEL} and {SERVER_LABEL}"
    elif labels[INSTANCE_LABEL] != instance:
        row["why_not"] = f"{INSTANCE_LABEL} is {labels[INSTANCE_LABEL]!r}, this instance is {instance!r}"
    elif labels[SERVER_LABEL] != name:
        row["why_not"] = f"{SERVER_LABEL} is {labels[SERVER_LABEL]!r}, not {name!r}"
    else:
        row["owned"] = True
    return row


def labelled_strays(servers: list[dict], containers: list[dict], instance: str) -> list[dict]:
    """Containers labelled for this instance that no registry entry with kind container names: refused,
    reported."""
    entries = {s["name"]: (runtime_of(s) or {}) for s in servers}
    out = []
    for c in containers:
        labels = c.get("Labels") or {}
        if labels.get(INSTANCE_LABEL) != instance:
            continue
        entry = entries.get(labels.get(SERVER_LABEL, ""))
        if entry is None or entry.get("kind") != "container" or entry.get("service") != labels.get(SERVICE_LABEL):
            out.append({"container": c["Names"][0].lstrip("/"), "service": labels.get(SERVICE_LABEL),
                        "server": labels.get(SERVER_LABEL),
                        "why": "labelled for this instance, but no registry entry with kind container names it"})
    return out


class Registry:
    """Read-only view for `GET /v1/servers`."""

    def __init__(self, servers: Callable[[], list[dict]], docker_get: Callable[[str], object],
                 project: Callable[[], str]):
        self._servers, self._get, self._project = servers, docker_get, project

    def report(self) -> dict:
        servers = [s for s in self._servers() if isinstance(s, dict) and isinstance(s.get("name"), str)]
        project = self._project()
        instance = instance_id(project)
        # Every container on the host: an MCP server may live in another compose project (its own stack).
        # The labels, not the project, decide ownership.
        containers = self._get("/containers/json?all=1")
        rows = [ownership(s, containers, instance) for s in servers]
        return {"instance": instance, "servers": rows, "strays": labelled_strays(servers, containers, instance),
                "problems": [p for s in servers for p in runtime_problems(s)]}
