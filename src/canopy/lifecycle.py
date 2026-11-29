"""MCP server registry, ownership and lifecycle (docs/mcp-lifecycle.md).

Each `servers.json` entry may carry a `runtime` block saying how the server runs and whether Canopy may
start and stop it. This module validates those blocks and reports, per entry, whether Canopy owns it: a
`container` entry is owned only when its compose service's container carries both
`canopy.instance=<this instance>` and `canopy.server=<entry name>`. The Manager acts only on owned servers.

Docker is read through the read-only socket proxy (component `resources`); the manager below starts and stops
through a second proxy that allows only that (component `lifecycle`).
"""
from __future__ import annotations

import os
import re
import socket
import threading
import time
from typing import Callable
from urllib.parse import urlsplit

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


# --- step 2: the manager (start, stop, ensure_up, idle stop) ---------------------------------

class LifecycleError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def url_reachable(url: str, timeout: float = 2) -> bool:
    """The server answers on its port. Enough to send the call: the gateway opens its own session."""
    u = urlsplit(url)
    if not u.hostname:
        return True
    try:
        socket.create_connection((u.hostname, u.port or (443 if u.scheme == "https" else 80)), timeout).close()
        return True
    except OSError:
        return False


class Manager:
    """Starts and stops the containers of servers Canopy owns, and only those (see `ownership`).

    Reads go through the read-only proxy (`get`); start and stop through a separate proxy that allows only
    those two calls (`post`, component `lifecycle`). Every action re-checks ownership first. `ensure_up` is
    what the waker calls on each request: it records the call, and starts an owned, stopped
    `on_demand` or `always` server. Anything not owned is left alone and reported as unmanaged, so a call to
    an ordinary server is never held up. `reap` stops owned `on_demand` servers idle for `idle_minutes`.
    """

    def __init__(self, servers: Callable[[], list[dict]], get: Callable[[str], object],
                 post: Callable[[str], None], project: Callable[[], str],
                 reachable: Callable[[str], bool] = url_reachable, clock: Callable[[], float] | None = None,
                 sleep: Callable[[float], None] | None = None, expand: Callable[[dict], dict] = lambda s: s):
        self._servers, self._get, self._post, self._project = servers, get, post, project
        self._reachable, self._expand = reachable, expand
        self._clock, self._sleep = clock or time.time, sleep or time.sleep
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self.last_call: dict[str, float] = {}
        self.first_seen_up: dict[str, float] = {}
        self.last_start: dict[str, dict] = {}

    def _entry(self, name: str) -> dict:
        for s in self._servers():
            if isinstance(s, dict) and s.get("name") == name:
                return s
        raise LifecycleError(404, f"no server {name} in the registry")

    def _lock(self, name: str):
        with self._guard:
            return self._locks.setdefault(name, threading.Lock())

    def _row(self, server: dict) -> tuple[dict, dict | None]:
        containers = self._get("/containers/json?all=1")
        row = ownership(server, containers, instance_id(self._project()))
        rt = runtime_of(server) or {}
        mine = [c for c in containers if (c.get("Labels") or {}).get(SERVICE_LABEL) == rt.get("service")]
        return row, (mine[0] if row["owned"] else None)

    def _owned(self, name: str) -> tuple[dict, dict, dict]:
        server = self._entry(name)
        row, container = self._row(server)
        if not row["owned"]:
            raise LifecycleError(409, f"{name} is not Canopy's to manage: {row['why_not']}")
        return server, row, container

    def start(self, name: str) -> dict:
        server, row, container = self._owned(name)
        return self._start(server, container)

    def stop(self, name: str) -> dict:
        server, row, container = self._owned(name)
        with self._lock(name):
            if container.get("State") == "running":
                self._post(f"/containers/{container['Id']}/stop?t=10")
            self.first_seen_up.pop(name, None)
        return {"name": name, "stopped": True}

    def ensure_up(self, name: str) -> dict:
        self.last_call[name] = self._clock()
        try:
            server = self._entry(name)
        except LifecycleError:
            return {"name": name, "managed": False, "why_not": "not in the registry"}
        row, container = self._row(server)
        if not row["owned"]:
            return {"name": name, "managed": False, "why_not": row["why_not"]}
        if row["lifecycle"] == "manual" or container.get("State") == "running":
            return {"name": name, "managed": True, "started": False, "state": container.get("State")}
        return self._start(server, container)

    def _start(self, server: dict, container: dict) -> dict:
        name, rt = server["name"], runtime_of(server)
        with self._lock(name):   # concurrent calls wait on the same start
            t0 = self._clock()
            current = self._get(f"/containers/{container['Id']}/json")
            if (current.get("State") or {}).get("Running") is not True:
                self._post(f"/containers/{container['Id']}/start")
            url = self._expand(server).get("url") or ""
            deadline = t0 + rt["start_timeout_sec"]
            while True:
                state = self._get(f"/containers/{container['Id']}/json").get("State") or {}
                health = (state.get("Health") or {}).get("Status")
                # Ready: running, not unhealthy, and its port answers. Not "healthy": a healthcheck with a long
                # interval and no start period reports "starting" for that whole interval (60 s seen live).
                if state.get("Running") and health != "unhealthy" and (not url or self._reachable(url)):
                    break
                if self._clock() > deadline:
                    raise LifecycleError(504, f"{name} did not start within {rt['start_timeout_sec']}s "
                                              f"(state {state.get('Status')}, health {health})")
                self._sleep(0.5)
            took = round(self._clock() - t0, 2)
            self.first_seen_up[name] = self._clock()
            self.last_start[name] = {"at": self._clock(), "seconds": took}
            return {"name": name, "managed": True, "started": True, "seconds": took}

    def reap(self) -> list[str]:
        """Stop owned on_demand servers with no call for idle_minutes. Idle time counts from the last call,
        or from when the manager first saw the server up, whichever is later."""
        stopped = []
        now = self._clock()
        containers = self._get("/containers/json?all=1")
        instance = instance_id(self._project())
        for server in self._servers():
            if not isinstance(server, dict) or not isinstance(server.get("name"), str):
                continue
            row = ownership(server, containers, instance)
            if not row["owned"] or row["lifecycle"] != "on_demand" or row["state"] != "running":
                continue
            name = server["name"]
            since = max(self.last_call.get(name, 0), self.first_seen_up.setdefault(name, now))
            if now - since >= runtime_of(server)["idle_minutes"] * 60:
                try:
                    self.stop(name)
                    stopped.append(name)
                except LifecycleError:
                    pass
        return stopped

    def annotate(self, rows: list[dict]) -> list[dict]:
        """Add last call, idle time and the last cold start to /v1/servers rows."""
        now = self._clock()
        for r in rows:
            last = self.last_call.get(r["name"])
            r["last_call_ago_sec"] = round(now - last) if last else None
            r["last_start_sec"] = (self.last_start.get(r["name"]) or {}).get("seconds")
        return rows
