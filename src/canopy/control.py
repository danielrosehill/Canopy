"""Control logic behind the API: bring the gateway to the state the config describes.

Only this code holds the gateway's admin token. It works over the gateway's REST API, since
the gateway's CLI is not in this image. Writes are believed only once a read agrees.

Group rules, each learned from a failure:

- A group update keeps any list it was not given, and the stored and live groups then
  disagree until a restart, so groups are deleted and created.
- A create that names an unregistered server fails after the delete, so membership is
  checked first, and the old definition is restored if the create still fails.
- A new server does not join an existing group by itself, so groups are rebuilt
  whenever a server was registered.
- A create is refused if the group would hold a disabled tool, named or through its server
  ("does not exist or is disabled"). One disabled tool once made every rebuild of a whole-server
  group fail, after the delete and with no way back, so disabled tools are left out of every
  definition sent, the restored one too. A disabled tool is out of every group anyway.

The gateway has no update for a server or a group, so a change is a delete and a create. If the
create fails, whatever was there goes back: a bad edit must not cost something that worked. A
server's old definition comes from the gateway, since only it holds the expanded credentials.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import httpx

from . import gateway as gw
from . import index as ix
from .lifecycle import RUNTIME_KEY, runtime_problems
from .waker import via_waker

ADMIN_DIR = Path(os.environ.get("CANOPY_ADMIN_DIR", "/admin"))
CONFIG = Path(os.environ.get("CANOPY_CONFIG", "/config"))
MODE = os.environ.get("SERVER_MODE", "enterprise")
CORE_GROUP = os.environ.get("CORE_GROUP", "core")
REGISTER_TIMEOUT = float(os.environ.get("REGISTER_TIMEOUT_SEC", "30"))
REGISTER_SETTLE = float(os.environ.get("REGISTER_SETTLE_SEC", "30"))
ALERT_WEBHOOK = os.environ.get("CANOPY_ALERT_WEBHOOK", "")

BUILTIN_SERVERS = [
    {"name": "catalogue", "transport": "streamable_http", "url": "http://catalogue:3000/mcp",
     "description": "Search and read skills, plugins, MCP servers and tools"},
    {"name": "toolbox", "transport": "streamable_http", "url": "http://toolbox:3000/mcp",
     "description": "Call any gateway tool that is not listed natively"},
]
BUILTIN_NAMES = {s["name"] for s in BUILTIN_SERVERS}
AGENT_TOKEN, ADMIN_TOKEN, STATE = "agent", "admin", "registered.json"
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class ControlError(Exception):
    """A request that cannot be done, with the HTTP status that says why."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def check_name(name: object) -> str:
    """Names go into gateway URLs, so they may not contain a path."""
    if not isinstance(name, str) or not _NAME.fullmatch(name) or ".." in name:
        raise ControlError(400, f"invalid name {name!r}")
    return name


def match_owner(path: Path) -> None:
    """Files take the owner of their folder, so that `canopy init`'s user can read them."""
    try:
        st = path.parent.stat()
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass


def write_secret(path: Path, value: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=mode)
    path.chmod(mode)
    path.write_text(value + "\n")
    match_owner(path)


def write_json(path: Path, doc: dict) -> None:
    """Atomic, so a crash cannot leave half a config."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    os.replace(tmp, path)
    match_owner(path)


def read_json(path: Path) -> dict:
    """A config or state file, or {} if there is none. A file that is not a JSON object is a 500 that
    names the file, not a bare traceback: it is the operator's to fix, and nothing should overwrite it."""
    if not path.exists():
        return {}
    try:
        doc = json.loads(path.read_text())
    except ValueError as e:
        raise ControlError(500, f"{path.name} is not JSON: {e}") from None
    if not isinstance(doc, dict):
        raise ControlError(500, f"{path.name} must be a JSON object")
    return doc


def expand(value: object, env: dict[str, str]) -> object:
    """Replace ${VAR} in every string. A variable that is not set raises: registering
    an upstream with an empty credential fails later and less clearly."""
    if isinstance(value, str):
        def sub(m: re.Match) -> str:
            if m[1] not in env:
                raise KeyError(m[1])
            return env[m[1]]
        return _VAR.sub(sub, value)
    if isinstance(value, list):
        return [expand(v, env) for v in value]
    if isinstance(value, dict):
        return {k: expand(v, env) for k, v in value.items()}
    return value


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def server_digest(server: dict) -> str:
    """What decides whether a server is registered again. `runtime` is Canopy's own (start and stop), not the
    gateway's, so changing it never re-registers."""
    return digest({k: v for k, v in server.items() if k != RUNTIME_KEY})


# Essential: listed natively in the core group whenever registered, never left to progressive discovery.
# The inbox is how a person hands things to agents, so an agent must see it without searching.
ESSENTIAL_SERVERS = ("inbox",)


def merged_groups(groups: list[dict], servers: list[dict] | None = None) -> list[dict]:
    """User groups, with the core group always carrying catalogue, toolbox and any essential server registered."""
    builtin = [s["name"] for s in BUILTIN_SERVERS]
    builtin += [n for n in ESSENTIAL_SERVERS if any(x.get("name") == n for x in servers or [])]
    out = [dict(g) for g in groups]
    core = next((g for g in out if g["name"] == CORE_GROUP), None)
    if core is None:
        core = {"name": CORE_GROUP, "description": "Search plus the long-tail tool caller"}
        out.insert(0, core)
    core["included_servers"] = list(dict.fromkeys([*builtin, *core.get("included_servers", [])]))
    if gw.ADMIN_TOOLS:
        core["excluded_tools"] = list(dict.fromkeys([*core.get("excluded_tools", []), *gw.ADMIN_TOOLS]))
    return out


def config_groups(doc: dict) -> tuple[list[dict], list[dict]]:
    return doc["groups"], doc.get("servers", [])


# Canopy-only keys, never sent to the gateway. On a group: the confirmation policy. On a server:
# what happens to tools a refresh finds that were not there before.
POLICY_KEYS = ("confirm", "no_confirm")
SERVER_KEYS = ("new_tools", "disabled_tools")
HUB_KEY = "hub"   # Canopy's own, never sent to the gateway (docs/hubs.md)
# on_demand servers are registered through the waker (src/canopy/waker.py); empty: registered directly
WAKER_URL = os.environ.get("CANOPY_WAKER_URL", "")
HUB_ROLES = ("remote",)
HUB_FIELDS = ("role", "site", "direct_url", "exposes")


def gateway_group(group: dict) -> dict:
    return {k: v for k, v in group.items() if k not in POLICY_KEYS}


def needs_confirmation(annotations: dict | None) -> tuple[bool, str]:
    """Whether a client should read a call back and get an explicit yes first, from the tool's
    MCP annotations. A missing hint takes the MCP default (readOnlyHint false, destructiveHint
    true, openWorldHint true), so a tool with no annotations needs confirmation."""
    a = annotations or {}
    if a.get("readOnlyHint", False):
        return False, "readOnlyHint"
    if not a:
        return True, "no annotations, so the MCP defaults apply: destructive, open world"
    if a.get("destructiveHint", True):
        return True, "destructiveHint"
    if a.get("openWorldHint", True):
        return True, "openWorldHint"
    return False, "not destructive, closed world"


def group_members(group: dict, tools: list[dict]) -> list[dict]:
    """The enabled tools a group resolves to: its named tools plus its servers' tools, less exclusions."""
    named, servers = set(group.get("included_tools", [])), set(group.get("included_servers", []))
    excluded = set(group.get("excluded_tools", []))
    return [t for t in tools if t.get("enabled", True) and t["name"] not in excluded
            and (t["name"] in named or t["name"].split("__")[0] in servers)]


SIGNER_PORT = 8100


def federated(servers: list[dict]) -> list[dict]:
    """A server entry with `profiles` is one upstream serving several identities (docs/federation.md).
    Each profile becomes its own registration, `<name>-<profile>`, at the signer that sits in front of
    the upstream and signs that profile's identity onto every request. The identities stay in the
    config and the signer: the gateway only ever sees the profile names."""
    out = []
    for s in servers:
        if not isinstance(s, dict) or "profiles" not in s:
            out.append(s)
            continue
        host = s.get("signer_host", s["name"])
        base = s.get("description") or s["name"]
        extra = {k: s[k] for k in SERVER_KEYS if k in s}
        for profile, value in s["profiles"].items():
            described = value.get("description") if isinstance(value, dict) else None
            out.append({"name": f"{s['name']}-{profile}", "transport": "streamable_http",
                        "url": f"http://{host}:{SIGNER_PORT}/p/{profile}/mcp",
                        "bearer_token": "${CANOPY_SIGNER_TOKEN}",
                        "description": described or f"{base} (profile {profile})", **extra})
    return out


def hub_problems(server: dict) -> list[str]:
    """What is wrong with a server entry's `hub` block (docs/hubs.md). None when it has none."""
    name, hub = server.get("name"), server.get(HUB_KEY)
    if hub is None:
        return []
    if not isinstance(hub, dict):
        return [f"{name}: `hub` is an object: {{role, site, direct_url, exposes}}"]
    out = [f"{name}: `hub` has no field {k!r}" for k in hub if k not in HUB_FIELDS]
    if hub.get("role") not in HUB_ROLES:
        out.append(f"{name}: `hub.role` is one of {list(HUB_ROLES)}: a hub registers remote hubs, never its parent")
    if "site" in hub and not (isinstance(hub["site"], str) and _NAME.fullmatch(hub["site"])):
        out.append(f"{name}: `hub.site` is a name: letters, digits, . _ -")
    url = hub.get("direct_url")
    if url is not None and not (isinstance(url, str) and re.match(r"https?://", url)):
        out.append(f"{name}: `hub.direct_url` is an http(s) URL")
    if "exposes" in hub and not isinstance(hub["exposes"], str):
        out.append(f"{name}: `hub.exposes` names the group or profile the remote hub serves")
    if "profiles" in server:
        out.append(f"{name}: a hub entry cannot have `profiles`")
    return out


def hub_site(server: dict) -> str:
    return (server.get(HUB_KEY) or {}).get("site") or server["name"]


def hub_routes(servers: list[dict], tools: list[str], site: str | None) -> tuple[list[str], list[str]]:
    """Read the tool names that came in through remote hubs for the two hairpins they can show
    (docs/hubs.md, rules 1 and 2). A name is `<hub>__<server>__...__<tool>`, one prefix per hop.

    Loops (rule 2), returned first: a prefix repeats, or names this hub's own site, so the call goes
    out and comes back. Second routes (rule 1), returned second: a hop names another hub that is
    registered here directly, so the same site is reached two ways and one of them is the long way."""
    hubs = {s["name"]: s for s in servers if isinstance(s, dict) and s.get(HUB_KEY)}
    loops, twice = [], []
    for t in tools:
        hops = t.split("__")[:-1]
        if not hops or hops[0] not in hubs:
            continue
        via, rest = hops[0], hops[1:]
        if len(set(hops)) < len(hops) or (site and site in rest):
            loops.append(f"{t}: came back round through {via}")
            continue
        for other in hubs:
            if other != via and (other in rest or hub_site(hubs[other]) in rest):
                twice.append(f"{t}: reaches {other} through {via}, and {other} is registered here directly")
                break
    return loops, twice


def buildable(group: dict, disabled: set[str]) -> dict:
    """The definition the gateway will accept: Canopy-only keys gone, and disabled tools left out."""
    out = gateway_group(group)
    if not disabled:
        return out
    if "included_tools" in out:
        out["included_tools"] = [t for t in out["included_tools"] if t not in disabled]
    servers = set(out.get("included_servers", []))
    extra = sorted(t for t in disabled if t.split("__")[0] in servers)
    if extra:
        out["excluded_tools"] = list(dict.fromkeys([*out.get("excluded_tools", []), *extra]))
    return out


def group_servers(group: dict) -> set[str]:
    named = {t.split("__")[0] for t in group.get("included_tools", [])}
    return set(group.get("included_servers", [])) | named


class Gateway:
    """The gateway's REST API, with reads that check each write."""

    def __init__(self, token: str, transport: httpx.BaseTransport | None = None):
        self.http = httpx.Client(base_url=gw.GATEWAY_URL, timeout=REGISTER_TIMEOUT, transport=transport,
                                 headers={"Authorization": f"Bearer {token}"} if token else {})

    def servers(self) -> list[dict]:
        r = self.http.get("/api/v0/servers")
        r.raise_for_status()
        return r.json()

    def disabled_tools(self) -> set[str]:
        return {t["name"] for t in self.tools() if t.get("enabled") is False}

    def server_names(self) -> set[str]:
        return {s["name"] for s in self.servers()}

    def groups(self) -> list[dict]:
        r = self.http.get("/api/v0/tool-groups")
        r.raise_for_status()
        return r.json()

    def tools(self, server: str | None = None) -> list[dict]:
        r = self.http.get("/api/v0/tools", params={"server": server} if server else None)
        r.raise_for_status()
        return r.json()

    def set_server_enabled(self, name: str, on: bool) -> None:
        self.http.post(f"/api/v0/servers/{name}/{'enable' if on else 'disable'}").raise_for_status()
        record = next((s for s in self.servers() if s["name"] == name), {})
        if record.get("enabled") is not on:
            raise RuntimeError(f"the gateway still has {name} enabled={record.get('enabled')}")

    def set_tool_enabled(self, name: str, on: bool) -> None:
        self.http.post(f"/api/v0/tools/{'enable' if on else 'disable'}", params={"entity": name}).raise_for_status()
        record = next((t for t in self.tools(name.split("__")[0]) if t["name"] == name), {})
        if record.get("enabled") is not on:
            raise RuntimeError(f"the gateway still has {name} enabled={record.get('enabled')}")

    def saved_server(self, name: str) -> dict | None:
        """What `name` was registered with, in the form a registration takes."""
        r = self.http.get("/api/v0/server_configs")
        r.raise_for_status()
        return next((c for c in r.json() if c.get("name") == name), None)

    def _put_back(self, previous: dict | None) -> str:
        """Words for the error, so that it says what state the failure left."""
        if previous is None:
            return ""
        name = previous["name"]
        try:
            self.http.delete(f"/api/v0/servers/{name}")
            self.http.post("/api/v0/servers", json=previous)
            if name in self.server_names():
                return "; the previous definition was restored"
        except httpx.HTTPError as e:
            return f"; restoring the previous definition failed too: {e}"
        return "; restoring the previous definition failed too"

    def register(self, server: dict) -> None:
        """A registration can time out even though it worked, so the server list decides. The
        gateway lists a server before it has fetched the tools, so after a timeout the tools
        have to arrive too, or a group built next would miss them."""
        server = {k: v for k, v in server.items() if k not in SERVER_KEYS and k not in (HUB_KEY, RUNTIME_KEY)}
        name = server["name"]
        previous = self.saved_server(name)
        self.http.delete(f"/api/v0/servers/{name}")
        err, timed_out = "", False
        try:
            r = self.http.post("/api/v0/servers", json=server)
            if not r.is_success:
                err = r.text[:300]
        except httpx.TimeoutException:
            err, timed_out = "timed out", True
        if name not in self.server_names():
            raise RuntimeError((err or "the gateway accepted it, but does not list it") + self._put_back(previous))
        if timed_out and not self._tools_arrive(name):
            raise RuntimeError(f"timed out, and no tools arrived within {REGISTER_SETTLE:.0f}s"
                               + self._put_back(previous))

    def _tools_arrive(self, name: str) -> bool:
        deadline = time.time() + REGISTER_SETTLE
        while not any(t["name"].startswith(f"{name}__") for t in self.tools()):
            if time.time() > deadline:
                return False
            time.sleep(0.5)
        return True

    def deregister(self, name: str) -> None:
        self.http.delete(f"/api/v0/servers/{name}")
        if name in self.server_names():
            raise RuntimeError(f"the gateway still lists {name}")

    def ensure_identity(self, kind: str, name: str, path: Path) -> bool:
        """Create an identity with a token we choose and store. If the token file was
        lost, the identity is replaced, since the gateway cannot show it again."""
        if path.exists() and path.read_text().strip():
            return False
        token = secrets.token_urlsafe(32)
        endpoint = {"client": "clients", "user": "users"}[kind]
        self.http.delete(f"/api/v0/{endpoint}/{name}")
        body = ({"name": name, "allow_list": ["*"], "access_token": token} if kind == "client"
                else {"username": name, "access_token": token})
        self.http.post(f"/api/v0/{endpoint}", json=body).raise_for_status()
        write_secret(path, token)
        return True

    def rebuild_group(self, group: dict, registered: set[str], disabled: set[str] | None = None) -> None:
        name = group["name"]
        missing = group_servers(group) - registered
        if missing:
            raise RuntimeError(f"names unregistered servers: {sorted(missing)}")
        disabled = self.disabled_tools() if disabled is None else disabled
        live = self.http.get(f"/api/v0/tool-groups/{name}")
        if not live.is_success and live.status_code != 404:   # no copy to go back to, so change nothing
            raise RuntimeError(f"cannot read the current group: {live.status_code}")
        self.http.delete(f"/api/v0/tool-groups/{name}")
        created, timed_out = False, False
        try:
            r = self.http.post("/api/v0/tool-groups", json=buildable(group, disabled))
            created, why = r.is_success, r.text[:300]
        except httpx.TimeoutException as e:   # as with a server, it may have worked anyway
            timed_out, why = True, str(e) or "timed out"
        except httpx.HTTPError as e:
            why = str(e)
        try:
            listed = self.http.get(f"/api/v0/tool-groups/{name}").is_success
        except httpx.HTTPError as e:
            raise RuntimeError(f"cannot tell whether group {name} exists: {e}") from None
        if listed and (created or timed_out):
            return
        if created:
            raise RuntimeError("the gateway accepted it, but does not list it")
        if not live.is_success:
            raise RuntimeError(f"create failed: {why}")
        old = buildable({k: v for k, v in live.json().items() if not k.endswith("_endpoint")}, disabled)
        try:
            restored = self.http.post("/api/v0/tool-groups", json=old).is_success
        except httpx.HTTPError:
            restored = False
        raise RuntimeError(f"create failed, previous definition {'restored' if restored else 'NOT restored'}: {why}")

    def delete_group(self, name: str) -> None:
        self.http.delete(f"/api/v0/tool-groups/{name}")
        if self.http.get(f"/api/v0/tool-groups/{name}").is_success:
            raise RuntimeError(f"the gateway still lists group {name}")


def wait_for_gateway(seconds: int = 120) -> None:
    deadline = time.time() + seconds
    while True:
        try:
            if httpx.get(f"{gw.GATEWAY_URL}/health", timeout=5).is_success:
                return
        except httpx.HTTPError:
            pass
        if time.time() > deadline:
            raise ControlError(503, f"gateway did not answer at {gw.GATEWAY_URL} within {seconds}s")
        time.sleep(2)


def ask_catalogue_to_sync(attempts: int = 5) -> str | None:
    """Ask the catalogue to refresh its copy of the gateway's servers and tools, which is what a
    change made here moves. The error, if the catalogue could not be reached."""
    for attempt in range(attempts):
        try:
            gw.McpClient(f"{gw.GATEWAY_URL}/mcp", timeout=30, name="canopy-api").call(
                "catalogue__sync", {"gateway": True})
            return None
        except Exception as e:  # noqa: BLE001
            if attempt == attempts - 1:
                return str(e)
            time.sleep(3)
    return None


class Control:
    """Every change to the gateway goes through here, one at a time."""

    def __init__(self, gateway: Callable[[str], Gateway] = Gateway, sync: Callable[[], str | None] = ask_catalogue_to_sync,
                 config: Path = CONFIG, admin_dir: Path = ADMIN_DIR, token_dir: Path = gw.TOKEN_DIR,
                 mode: str = MODE, env: dict[str, str] | None = None, alert_url: str = ALERT_WEBHOOK,
                 post: Callable = httpx.post):
        self.make_gateway, self.sync = gateway, sync
        self.config, self.admin_dir, self.token_dir, self.mode = config, admin_dir, token_dir, mode
        self.env = os.environ if env is None else env
        self.alert_url, self.post = alert_url, post
        self.alerted: list[str] = []   # the parts last reported as failing
        self.lock = threading.RLock()
        self.last_apply: dict | None = None
        self.extra_checks: dict[str, Callable[[], dict]] = {}   # parts /v1/status reports, set by `api`
        self.resources: Callable[[], dict] | None = None        # resource use for /v1/status, set by `api`
        self.registry: Callable[[], dict] | None = None         # GET /v1/servers (lifecycle), set by `api`
        self.manager = None                                     # lifecycle.Manager, set by `api`
        self._mcp = gw.McpClient(f"{gw.GATEWAY_URL}/mcp", timeout=10, name="canopy-status")
        self._gateway: tuple[str, Gateway] | None = None   # one client per admin token, not one per call
        self._gateway_lock = threading.Lock()

    # --- files ---------------------------------------------------------------------

    @property
    def servers_path(self) -> Path:
        return self.config / "servers.json"

    def read_config(self) -> dict:
        """servers.json as written. Change it through this, never through `effective_config`."""
        doc = read_json(self.servers_path)
        out = {"servers": doc.get("servers", []), "groups": doc.get("groups", [])}
        if "site" in doc:   # this hub's own site (docs/hubs.md)
            out["site"] = doc["site"]
        return out

    def effective_config(self) -> dict:
        """What the gateway should have: federated entries expanded into one server per profile."""
        doc = self.read_config()
        return {**doc, "servers": federated(doc["servers"])}

    @property
    def state_path(self) -> Path:
        return self.admin_dir / STATE

    def read_state(self) -> dict:
        return read_json(self.state_path)

    def write_state(self, state: dict) -> None:
        self.admin_dir.mkdir(parents=True, exist_ok=True)
        write_json(self.state_path, state)

    # --- identity ------------------------------------------------------------------

    def admin_token(self) -> str:
        """The admin token, initialising the server the first time."""
        if self.mode != "enterprise":
            return ""
        path = self.admin_dir / ADMIN_TOKEN
        if path.exists():
            return path.read_text().strip()
        r = httpx.post(f"{gw.GATEWAY_URL}/init", json={"mode": "enterprise"}, timeout=30)
        if not r.is_success:
            raise ControlError(500, "The gateway is already initialised but the admin token is gone. "
                                    "Restore it from a backup, or start again with an empty data folder, "
                                    "which deletes the gateway's data.")
        token = r.json()["admin_access_token"]
        write_secret(path, token)
        return token

    def gateway(self) -> Gateway:
        """One client, and its connection pool, for as long as the admin token stays the same. A new
        client per call left a pool behind on every status check."""
        token = self.admin_token()
        with self._gateway_lock:
            if self._gateway is None or self._gateway[0] != token:
                self._gateway = (token, self.make_gateway(token))
            return self._gateway[1]

    def agent_token(self) -> str | None:
        """None in development mode, where the gateway has no identities."""
        if self.mode != "enterprise":
            return None
        path = self.admin_dir / AGENT_TOKEN
        if not path.exists():
            raise ControlError(409, "no agent token yet: the seed has not finished")
        return path.read_text().strip()

    # --- apply ---------------------------------------------------------------------

    def _register_all(self, g: Gateway, servers: list[dict], state: dict, say) -> tuple[bool, list[str]]:
        """Register what changed. Returns (anything registered, failures)."""
        changed, failures = False, []
        live = g.server_names()
        for raw in [*BUILTIN_SERVERS, *servers]:
            name = raw.get("name", "?")
            builtin = raw in BUILTIN_SERVERS
            try:
                server = via_waker(expand(raw, self.env), WAKER_URL)
            except KeyError as e:
                failures.append(f"{name}: environment variable {e.args[0]} is not set")
                continue
            d = server_digest(server)
            if state.get(name) == d and name in live:
                if not builtin or self._builtin_current(g, server):
                    continue
                try:   # an update changed a built-in's tools: the gateway re-reads them only on registration
                    r = self._refresh(g, name)
                    changed = True
                    say(f"refreshed {name}: +{len(r['added'])} -{len(r['removed'])}")
                except (ControlError, RuntimeError, httpx.HTTPError) as e:
                    failures.append(f"{name}: {e}")
                continue
            was_off = set()
            if name in live and not builtin:   # registering again enables every tool: note what was off
                try:
                    was_off = {t["name"] for t in g.tools(name) if t.get("enabled") is False}
                except httpx.HTTPError:
                    pass
            if not builtin and not self._up_for_registration(name, failures):
                continue
            for attempt in range(20 if builtin else 1):   # built-ins may still be starting
                try:
                    g.register(server)
                    state[name] = d
                    changed = True
                    say(f"registered {name}")
                    if was_off:
                        self._keep_off(g, name, was_off, failures)
                    break
                except (RuntimeError, httpx.HTTPError) as e:
                    if attempt == (19 if builtin else 0):
                        failures.append(f"{name}: {e}")
                    else:
                        time.sleep(3)
        for raw in servers:   # the config's own list of tools to keep off, on every apply
            off = set(raw.get("disabled_tools", [])) if isinstance(raw, dict) else set()
            if off and raw.get("name") in g.server_names():
                self._keep_off(g, raw["name"], off, failures)
        return changed, failures

    def _keep_off(self, g: Gateway, server: str, names: set[str], failures: list[str]) -> None:
        """Disable whichever of `names` the server has and are enabled. Gone tools are skipped."""
        try:
            on = {t["name"] for t in g.tools(server) if t.get("enabled") is not False}
        except httpx.HTTPError as e:
            failures.append(f"{server}: cannot read its tools to keep some disabled: {e}")
            return
        for tool in sorted(names & on):
            try:
                g.set_tool_enabled(tool, False)
            except (RuntimeError, httpx.HTTPError) as e:
                failures.append(f"{tool}: could not disable: {e}")

    @staticmethod
    def _builtin_current(g: Gateway, server: dict) -> bool:
        """Whether the gateway lists the tools a built-in serves now. Measured on 2026-11-14: v1.09 added two
        catalogue tools, and after `canopy update` the gateway still had the old list until a manual refresh.
        If either side cannot answer, it counts as current, so a slow start never churns a registration."""
        try:
            served = {f"{server['name']}__{t['name']}" for t in gw.McpClient(server["url"], timeout=20).tools()}
            listed = {t["name"] for t in g.tools(server["name"])}
        except Exception:  # noqa: BLE001
            return True
        return not served or served == listed

    @staticmethod
    def _prunable(doc: dict, state: dict) -> tuple[list[str], dict[str, str]]:
        """Servers dropped from the config: those to remove, and those a group still holds. Only names
        in the state file are candidates, so a server registered by hand is never touched. A missing or
        empty config reads the same as one that was lost, so it removes nothing: use remove_server to
        take the last server out."""
        if not doc["servers"]:
            return [], {}
        keep = BUILTIN_NAMES | {s.get("name") for s in doc["servers"]}
        grouped = {n: x["name"] for x in merged_groups(doc["groups"], doc.get("servers")) for n in group_servers(x)}
        dropped = [n for n in state if not n.startswith("#") and n not in keep]
        return [n for n in dropped if n not in grouped], {n: grouped[n] for n in dropped if n in grouped}

    def _prune(self, g: Gateway, doc: dict, state: dict, say, failures: list[str]) -> None:
        if not doc["servers"]:
            say("no servers in the config, so nothing was pruned")
            return
        remove, held = self._prunable(doc, state)
        failures += [f"{n}: dropped from the config but still in group {group}" for n, group in held.items()]
        for name in remove:
            try:
                g.deregister(name)
            except (RuntimeError, httpx.HTTPError) as e:
                failures.append(f"{name}: {e}")
                continue
            state.pop(name)
            self.write_state(state)
            say(f"removed {name}")

    def apply(self) -> dict:
        """Bring the gateway to what the config describes. Safe to repeat."""
        log: list[str] = []
        with self.lock:
            wait_for_gateway()
            g = self.gateway()
            if self.mode == "enterprise":
                for kind, name, path in (("client", "canopy-services", self.token_dir / gw.SERVICES_TOKEN),
                                         ("user", "canopy-reader", self.token_dir / gw.READER_TOKEN),
                                         ("client", "canopy-agent", self.admin_dir / AGENT_TOKEN)):
                    if g.ensure_identity(kind, name, path):
                        log.append(f"created {kind} {name}")
            doc = self.effective_config()
            state = self.read_state()
            changed, failures = self._register_all(g, doc["servers"], state, log.append)
            self.write_state(state)

            wanted = merged_groups(doc["groups"], doc.get("servers"))
            d = digest(wanted)
            if changed or state.get("#groups") != d:
                registered, disabled = g.server_names(), g.disabled_tools()
                ok = True
                for group in wanted:
                    try:
                        g.rebuild_group(group, registered, disabled)
                        log.append(f"built group {group['name']}")
                    except (RuntimeError, httpx.HTTPError) as e:
                        ok = False
                        failures.append(f"group {group['name']}: {e}")
                if ok:
                    state["#groups"] = d
                    self.write_state(state)

            self._prune(g, doc, state, log.append, failures)

            warnings: list[str] = []
            if any(isinstance(s, dict) and s.get(HUB_KEY) for s in doc["servers"]):
                try:
                    loops, twice = hub_routes(doc["servers"], [t["name"] for t in g.tools()], doc.get("site"))
                    failures += [f"hub loop: {x}" for x in loops]
                    warnings += [f"hub hairpin: {x}" for x in twice]
                except httpx.HTTPError as e:
                    failures.append(f"hub check: {e}")

            err = self.sync()
            if err:
                failures.append(f"catalogue sync: {err}")
            else:
                log.append("asked the catalogue to sync")
            self.last_apply = {"at": time.time(), "ok": not failures, "failures": failures}
            out = {"ok": not failures, "log": log, "failures": failures}
            if warnings:
                out["warnings"] = warnings
            return out

    # --- check before applying ------------------------------------------------------

    def validate(self) -> dict:
        """What is wrong with the config, without touching anything. Groups are checked against the
        config and, if it answers, the gateway, since a group may name a server registered by hand."""
        try:
            doc = json.loads(self.servers_path.read_text()) if self.servers_path.exists() else {}
        except ValueError as e:
            return {"ok": False, "problems": [f"servers.json is not JSON: {e}"]}
        if not isinstance(doc, dict) or not all(isinstance(doc.get(k, []), list) for k in ("servers", "groups")):
            return {"ok": False, "problems": ["servers.json must be an object with `servers` and `groups` lists"]}
        problems, seen = [], set()
        site = doc.get("site")
        if site is not None and not (isinstance(site, str) and _NAME.fullmatch(site)):
            problems.append("`site` is this hub's site name: letters, digits, . _ -")
        hub_sites: dict[str, str] = {}
        for s in doc.get("servers", []):
            if not isinstance(s, dict) or s.get(HUB_KEY) is None or not isinstance(s.get("name"), str):
                continue
            if bad := hub_problems(s):
                problems += bad
                continue
            other = hub_sites.setdefault(hub_site(s), s["name"])
            if other != s["name"]:
                problems.append(f"{s['name']}: site {hub_site(s)!r} is already reached through {other}")
            if site and hub_site(s) == site:
                problems.append(f"{s['name']}: site {site!r} is this hub's own site: that is a loop")
        for s in doc.get("servers", []):
            if isinstance(s, dict) and "profiles" in s:
                profiles = s["profiles"]
                if not (isinstance(profiles, dict) and profiles and all(
                        isinstance(v, str) or (isinstance(v, dict) and isinstance(v.get("identity"), str))
                        for v in profiles.values())):
                    problems.append(f"{s.get('name')}: `profiles` maps each profile to an identity, "
                                    "or to {identity, description}")
                    continue
                for profile in profiles:
                    if not re.fullmatch(r"[a-z0-9][a-z0-9_]*", profile):
                        problems.append(f"{s.get('name')}: profile {profile!r}: lower case letters, digits, _")
                if "CANOPY_SIGNER_TOKEN" not in self.env:
                    problems.append(f"{s.get('name')}: CANOPY_SIGNER_TOKEN is not set, and the signer needs it")
        for s in federated(doc.get("servers", [])):
            name = s.get("name") if isinstance(s, dict) else None
            try:
                check_name(name)
            except ControlError as e:
                problems.append(f"server: {e}")
                continue
            if name in seen:
                problems.append(f"{name}: named twice")
            if name in BUILTIN_NAMES:
                problems.append(f"{name}: is built in")
            seen.add(name)
            problems += runtime_problems(s)
            if s.get("new_tools", "enabled") not in ("enabled", "disabled"):
                problems.append(f"{name}: `new_tools` is enabled or disabled")
            off = s.get("disabled_tools", [])
            if not (isinstance(off, list) and all(isinstance(t, str) and t.startswith(f"{name}__") for t in off)):
                problems.append(f"{name}: `disabled_tools` lists this server's tool names ({name}__...)")
            try:
                expand(s, self.env)
            except KeyError as e:
                problems.append(f"{name}: environment variable {e.args[0]} is not set")
        known = seen | BUILTIN_NAMES
        try:
            known |= self.gateway().server_names()
        except (httpx.HTTPError, ControlError):
            pass
        groups = set()
        for x in doc.get("groups", []):
            name = x.get("name") if isinstance(x, dict) else None
            try:
                check_name(name)
            except ControlError as e:
                problems.append(f"group: {e}")
                continue
            if name in groups:
                problems.append(f"group {name}: named twice")
            groups.add(name)
            if missing := group_servers(x) - known:
                problems.append(f"group {name}: names unregistered servers: {sorted(missing)}")
            for key in POLICY_KEYS:
                if not (isinstance(x.get(key, []), list) and all(isinstance(t, str) for t in x.get(key, []))):
                    problems.append(f"group {name}: `{key}` must be a list of tool names")
            if both := set(x.get("confirm", [])) & set(x.get("no_confirm", [])):
                problems.append(f"group {name}: in both confirm and no_confirm: {sorted(both)}")
        return {"ok": not problems, "problems": problems}

    def hubs(self) -> dict:
        """The remote hubs in the config, where clients can reach each one directly, and the hairpins
        their tool names show (docs/hubs.md)."""
        doc = self.effective_config()
        entries = [s for s in doc["servers"] if isinstance(s, dict) and s.get(HUB_KEY)]
        try:
            tools = [t["name"] for t in self.gateway().tools()]
        except (httpx.HTTPError, ControlError):
            tools = None
        out = []
        for s in entries:
            hub = s[HUB_KEY]
            row = {"name": s["name"], "site": hub_site(s), "role": hub.get("role"),
                   "direct_url": hub.get("direct_url"), "exposes": hub.get("exposes")}
            if tools is not None:
                row["tools"] = sum(t.startswith(f"{s['name']}__") for t in tools)
            out.append(row)
        loops, twice = hub_routes(doc["servers"], tools or [], doc.get("site"))
        return {"site": doc.get("site"), "hubs": out, "loops": loops, "hairpins": twice,
                "checked": tools is not None}

    def diff(self) -> dict:
        """What `apply` would do now, by name only. Values stay out: they may hold credentials."""
        checked = self.validate()
        if not checked["ok"]:
            return {**checked, "register": [], "remove": [], "blocked": {}, "rebuild_groups": []}
        doc, state, live = self.effective_config(), self.read_state(), self.gateway().server_names()
        register = []
        for raw in [*BUILTIN_SERVERS, *doc["servers"]]:
            name = raw["name"]
            if name not in live:
                register.append({"name": name, "why": "not on the gateway"})
            elif state.get(name) != server_digest(via_waker(expand(raw, self.env), WAKER_URL)):
                register.append({"name": name, "why": "changed" if name in state else "not registered by apply"})
        remove, held = self._prunable(doc, state)
        wanted = merged_groups(doc["groups"], doc.get("servers"))
        rebuild = [x["name"] for x in wanted] if register or state.get("#groups") != digest(wanted) else []
        return {"ok": True, "problems": [], "register": register, "remove": remove, "blocked": held,
                "rebuild_groups": rebuild,
                "unmanaged": sorted(live - BUILTIN_NAMES - {s["name"] for s in doc["servers"]} - set(remove) - set(held))}

    # --- single changes ------------------------------------------------------------

    def expanded(self, server: dict) -> dict:
        """A server with ${VAR}s filled in, for the lifecycle manager's reachability check."""
        try:
            return expand(server, self.env)
        except KeyError:
            return server

    def _up_for_registration(self, name: str, failures: list[str]) -> bool:
        """Registering makes the gateway connect and list tools, so a stopped on_demand server is started
        first. A server Canopy does not manage is left as it is. False when it would not start."""
        if self.manager is None:
            return True
        try:
            self.manager.ensure_up(name)
            return True
        except Exception as e:  # noqa: BLE001 - LifecycleError, or the proxies being off
            if getattr(e, "status", None) == 504:
                failures.append(f"{name}: {e}")
                return False
            return True

    def add_server(self, raw: dict, replace: bool = False) -> dict:
        name = check_name(raw.get("name"))
        if name in BUILTIN_NAMES:
            raise ControlError(400, f"{name} is built in")
        try:
            server = via_waker(expand(raw, self.env), WAKER_URL)
        except KeyError as e:
            raise ControlError(400, f"environment variable {e.args[0]} is not set") from None
        with self.lock:
            g = self.gateway()
            if name in g.server_names() and not replace:
                raise ControlError(409, f"{name} is already registered; set replace to overwrite it")
            failures: list[str] = []
            if not self._up_for_registration(name, failures):
                raise ControlError(504, failures[0])
            try:
                g.register(server)
            except RuntimeError as e:
                raise ControlError(502, f"{name}: {e}") from None
            doc = self.read_config()
            doc["servers"] = [s for s in doc["servers"] if s.get("name") != name] + [raw]
            write_json(self.servers_path, doc)
            state = self.read_state()
            state[name] = server_digest(server)
            self.write_state(state)
            rebuilt = self._rebuild_for(g, doc, name)
        return {"registered": name, "rebuilt_groups": rebuilt, "sync_error": self.sync()}

    @staticmethod
    def _rebuild_for(g: Gateway, doc: dict, name: str) -> list[str]:
        """On 0.4.7 a group follows the name, so this is a precaution. See the contract suite."""
        registered, rebuilt = g.server_names(), []
        for group in merged_groups(doc["groups"], doc.get("servers")):
            if name in group_servers(group):
                try:
                    g.rebuild_group(group, registered)
                except RuntimeError as e:
                    raise ControlError(502, f"{name} is registered, but group {group['name']}: {e}") from None
                rebuilt.append(group["name"])
        return rebuilt

    def _listed(self, g: Gateway, name: str) -> dict:
        check_name(name)
        record = next((s for s in g.servers() if s["name"] == name), None)
        if record is None:
            raise ControlError(404, f"no server {name}")
        return record

    def _bad_gateway(self, fn, *args) -> None:
        try:
            fn(*args)
        except RuntimeError as e:
            raise ControlError(502, str(e)) from None

    def set_server_enabled(self, name: str, on: bool) -> dict:
        """Takes an upstream out without forgetting it. This is the gateway's state, not the config's."""
        if name in BUILTIN_NAMES and not on:
            raise ControlError(400, f"{name} is built in")
        with self.lock:
            g = self.gateway()
            self._listed(g, name)
            self._bad_gateway(g.set_server_enabled, name, on)
        return {"server": name, "enabled": on, "sync_error": self.sync()}

    def set_tool_enabled(self, name: str, on: bool) -> dict:
        server = check_name(name).split("__")[0]
        if server in BUILTIN_NAMES and not on:
            raise ControlError(400, f"{server} is built in")
        with self.lock:
            g = self.gateway()
            if not any(t["name"] == name for t in g.tools(server)):
                raise ControlError(404, f"no tool {name}")
            self._bad_gateway(g.set_tool_enabled, name, on)
        return {"tool": name, "enabled": on, "sync_error": self.sync()}

    def _refresh(self, g: Gateway, name: str) -> dict:
        """Register a server again as it stands, the only way the gateway re-reads its tools. That
        clears what was disabled, so it is disabled again afterwards."""
        record = self._listed(g, name)
        before = {t["name"]: t.get("enabled") is not False for t in g.tools(name)}
        self._bad_gateway(g.register, g.saved_server(name))
        if record.get("enabled") is False:
            self._bad_gateway(g.set_server_enabled, name, False)
        after = {t["name"] for t in g.tools(name)}
        for tool in sorted(after):
            if before.get(tool) is False and record.get("enabled") is not False:
                self._bad_gateway(g.set_tool_enabled, tool, False)
        doc = self.effective_config()
        added = sorted(after - set(before))
        held: list[str] = []
        configured = next((s for s in doc["servers"] if s.get("name") == name), {})
        listed_off = set(configured.get("disabled_tools", [])) & after
        for tool in sorted(listed_off):
            self._bad_gateway(g.set_tool_enabled, tool, False)
        if added and before and configured.get("new_tools") == "disabled":
            for tool in added:   # a group that takes the whole server would list them at once
                self._bad_gateway(g.set_tool_enabled, tool, False)
            held = added
        joined = {x["name"]: [t for t in added if t not in held and t not in set(x.get("excluded_tools", []))]
                  for x in merged_groups(doc["groups"], doc.get("servers")) if name in x.get("included_servers", [])}
        return {"refreshed": name, "tools": len(after), "added": added, "removed": sorted(set(before) - after),
                "held_disabled": held, "joined_groups": {k: v for k, v in joined.items() if v},
                "rebuilt_groups": self._rebuild_for(g, doc, name)}

    def refresh_server(self, name: str) -> dict:
        with self.lock:
            reply = self._refresh(self.gateway(), name)
        return {**reply, "sync_error": self.sync()}

    def refresh_job(self) -> str:
        """The `tool-refresh` job. Disabled servers are left alone, and the built-ins change only with
        an update. One failure does not stop the rest, and each failure keeps its old definition."""
        lines, failures = [], []
        with self.lock:
            g = self.gateway()
            for s in sorted(g.servers(), key=lambda s: s["name"]):
                if s["name"] in BUILTIN_NAMES or s.get("enabled") is False:
                    continue
                try:
                    r = self._refresh(g, s["name"])
                    if r["added"] or r["removed"]:
                        held = f" ({len(r['held_disabled'])} held disabled)" if r["held_disabled"] else ""
                        lines.append(f"{s['name']}: +{len(r['added'])} -{len(r['removed'])}{held}")
                except (ControlError, httpx.HTTPError) as e:
                    failures.append(f"{s['name']}: {e}")
        err = self.sync()
        if err:
            failures.append(f"catalogue sync: {err}")
        if failures:
            raise RuntimeError("; ".join(failures))
        return "; ".join(lines) or "no tool lists changed"

    def remove_server(self, name: str) -> dict:
        check_name(name)
        if name in BUILTIN_NAMES:
            raise ControlError(400, f"{name} is built in")
        with self.lock:
            doc = self.read_config()
            using = [x["name"] for x in merged_groups(doc["groups"], doc.get("servers")) if name in group_servers(x)]
            if using:
                raise ControlError(409, f"{name} is in groups {using}: change those first")
            g = self.gateway()
            known = name in g.server_names() or any(s.get("name") == name for s in doc["servers"])
            if not known:
                raise ControlError(404, f"no server {name}")
            try:
                g.deregister(name)
            except RuntimeError as e:
                raise ControlError(502, str(e)) from None
            doc["servers"] = [s for s in doc["servers"] if s.get("name") != name]
            write_json(self.servers_path, doc)
            state = self.read_state()
            state.pop(name, None)
            self.write_state(state)
        return {"removed": name, "sync_error": self.sync()}

    def set_group(self, group: dict) -> dict:
        name = check_name(group.get("name"))
        with self.lock:
            doc = self.read_config()
            doc["groups"] = [x for x in doc["groups"] if x.get("name") != name] + [group]
            wanted = next(x for x in merged_groups(doc["groups"], doc.get("servers")) if x["name"] == name)
            g = self.gateway()
            try:
                g.rebuild_group(wanted, g.server_names())
            except RuntimeError as e:
                raise ControlError(400, f"group {name}: {e}") from None
            write_json(self.servers_path, doc)
        return {"group": name}

    def group_policy(self, name: str) -> dict:
        """Each tool in a group, and whether a client must confirm before calling it. The group's
        `confirm` and `no_confirm` lists win; otherwise the tool's annotations decide."""
        check_name(name)
        group = next((x for x in merged_groups(*config_groups(self.read_config())) if x["name"] == name), None)
        if group is None:
            raise ControlError(404, f"no group {name} in the config")
        force, waive = set(group.get("confirm", [])), set(group.get("no_confirm", []))
        out = []
        for t in sorted(group_members(group, self.gateway().tools()), key=lambda t: t["name"]):
            annotations = t.get("annotations") or {}
            if t["name"] in force:
                confirm, why = True, "group confirm list"
            elif t["name"] in waive:
                confirm, why = False, "group no_confirm list"
            else:
                confirm, why = needs_confirmation(annotations)
            out.append({"name": t["name"], "confirm": confirm, "why": why, "annotations": annotations})
        return {"group": name, "tools": out}

    def remove_group(self, name: str) -> dict:
        check_name(name)
        if name == CORE_GROUP:
            raise ControlError(400, f"{name} is the core group")
        with self.lock:
            g = self.gateway()
            try:
                g.delete_group(name)
            except RuntimeError as e:
                raise ControlError(502, str(e)) from None
            doc = self.read_config()
            doc["groups"] = [x for x in doc["groups"] if x.get("name") != name]
            write_json(self.servers_path, doc)
        return {"removed": name}

    # --- catalogue -----------------------------------------------------------------

    def _catalogue(self, tool: str, arguments: dict | None = None) -> str:
        try:
            return self._tool_text(f"catalogue__{tool}", arguments)
        except RuntimeError as e:
            raise ControlError(502, f"catalogue: {e}") from None

    def catalogue_sync(self, doc: dict) -> dict:
        args = {k: doc[k] for k in ("plugin", "force", "full", "gateway") if k in doc}
        if extra := set(doc) - set(args):
            raise ControlError(400, f"unknown fields: {sorted(extra)}")
        return json.loads(self._catalogue("sync", args))

    def embed_state(self, run: bool = False) -> dict:
        return json.loads(self._catalogue("embed", {"dry_run": not run}))

    def read_record(self, rid: str) -> dict:
        text = self._catalogue("read", {"ids": [rid]})
        header = text.split("\n", 2)[1] if text.count("\n") else "{}"
        if "error" in json.loads(header):
            raise ControlError(404, json.loads(header)["error"])
        return {"id": rid, "text": text}

    @property
    def marketplaces_path(self) -> Path:
        return self.config / "marketplaces.json"

    def _marketplace_doc(self) -> dict:
        doc = read_json(self.marketplaces_path)
        return {**doc, "marketplaces": doc.get("marketplaces", [])}

    @staticmethod
    def _marketplace_name(entry: dict) -> str:
        return ix.safe_name(entry.get("name") or entry["repo"].rstrip("/").rsplit("/", 1)[-1].removesuffix(".git"))

    def marketplaces(self) -> list[dict]:
        out = []
        for m in self._marketplace_doc()["marketplaces"]:
            name, plugins = self._marketplace_name(m), None
            try:
                plugins = json.loads(self._tool_text("catalogue__list", {
                    "kind": "plugin", "marketplace": name, "limit": 1}))["total"]
            except (RuntimeError, httpx.HTTPError, ValueError, KeyError):
                pass   # the list is in the config: a catalogue that is down must not hide it
            out.append({**m, "name": name, "plugins": plugins})
        return out

    def add_marketplace(self, doc: dict) -> dict:
        """A quick pass fetches a marketplace it has no clone of, so that is the sync this asks for. It
        runs in the background: a repo that cannot be read shows in `last_sync` and in /v1/status."""
        if extra := set(doc) - {"repo", "name", "ref"}:
            raise ControlError(400, f"unknown fields: {sorted(extra)}")
        try:
            ix.git_url(doc.get("repo"))
            ix.clean_ref(doc.get("ref"))
            name = self._marketplace_name(doc)
        except (ValueError, TypeError, AttributeError) as e:
            raise ControlError(400, f"needs a `repo`, as owner/name or an https URL: {e}") from None
        with self.lock:
            current = self._marketplace_doc()
            if any(self._marketplace_name(m) == name for m in current["marketplaces"]):
                raise ControlError(409, f"{name} is already listed")
            current["marketplaces"].append(doc)
            write_json(self.marketplaces_path, current)
        return {"added": name, "sync": self.catalogue_sync({})}

    def remove_marketplace(self, name: str) -> dict:
        with self.lock:
            current = self._marketplace_doc()
            kept = [m for m in current["marketplaces"] if self._marketplace_name(m) != name]
            if len(kept) == len(current["marketplaces"]):
                raise ControlError(404, f"no marketplace {name}")
            write_json(self.marketplaces_path, {**current, "marketplaces": kept})
        return {"removed": name, "sync": self.catalogue_sync({})}

    # --- status --------------------------------------------------------------------

    def _check_gateway(self) -> dict:
        health = httpx.get(f"{gw.GATEWAY_URL}/health", timeout=5)
        meta = httpx.get(f"{gw.GATEWAY_URL}/metadata", timeout=5)
        return {"ok": health.is_success, "mode": self.mode,
                "version": meta.json().get("version") if meta.is_success else None}

    def _check_upstreams(self) -> dict:
        """A server list that answers also proves the gateway can reach its database."""
        servers = self.gateway().servers()
        names = {s["name"] for s in servers}
        wanted = {s.get("name") for s in self.effective_config()["servers"]} | BUILTIN_NAMES
        missing = sorted(wanted - names)
        disabled = sorted(s["name"] for s in servers if s.get("enabled") is False)
        return {"ok": not missing, "registered": len(names), "missing": missing, "disabled": disabled}

    def _check_groups(self) -> dict:
        names = {x["name"] for x in self.gateway().groups()}
        wanted = {x["name"] for x in merged_groups(*config_groups(self.read_config()))}
        missing = sorted(wanted - names)
        return {"ok": not missing, "groups": len(names), "missing": missing}

    def _tool_text(self, name: str, arguments: dict | None = None) -> str:
        reply = self._mcp.call(name, arguments)
        text = "".join(c.get("text", "") for c in reply.get("content", []))
        if reply.get("isError"):
            raise RuntimeError(text[:300])
        return text

    def _check_catalogue(self) -> dict:
        health = json.loads(self._tool_text("catalogue__health"))
        return {"ok": bool(health.get("ok")), "counts": health.get("counts"),
                "problems": health.get("problems", []), "sync_running": health.get("sync_running")}

    def _check_toolbox(self) -> dict:
        self._tool_text("toolbox__list_servers")
        return {"ok": True}

    def health_job(self) -> str:
        """The `health` job: a failed check fails the run, so the record shows when it broke."""
        report = self.status()
        self.alert(report)
        if not report["ok"]:
            raise RuntimeError(json.dumps(report)[:2000])
        return json.dumps(report)

    def alert(self, report: dict) -> None:
        """Tell the webhook when the set of failing parts changes, and only then, so an outage is one
        message and its end another. `text` suits Slack and Mattermost, `content` Discord. If the
        message cannot be sent it is tried again on the next run."""
        failing = {k: v for k, v in report["components"].items() if not v["ok"]}
        names = sorted(failing)
        if names == self.alerted or not self.alert_url:
            return
        text = (f"Canopy: failing: {', '.join(names)}" if names
                else f"Canopy: recovered: {', '.join(self.alerted)}")
        try:
            self.post(self.alert_url, timeout=10, json={
                "text": text, "content": text, "ok": not names,
                "failing": {k: json.dumps(v)[:500] for k, v in failing.items()}}).raise_for_status()
        except httpx.HTTPError as e:
            print(f"alert not sent: {e!r}", flush=True)
            return
        self.alerted = names

    def status(self) -> dict:
        checks = {"gateway": self._check_gateway, "upstreams": self._check_upstreams,
                  "groups": self._check_groups, "catalogue": self._check_catalogue,
                  "toolbox": self._check_toolbox, **self.extra_checks}

        def run(check: Callable[[], dict]) -> dict:
            try:
                return check()
            except Exception as e:  # noqa: BLE001 - one broken part must not hide the others
                return {"ok": False, "error": str(e)[:300]}

        with ThreadPoolExecutor(len(checks) + 1) as pool:
            # Resource use is information, not health: it is measured alongside and never changes `ok`.
            usage = pool.submit(run, self.resources) if self.resources else None
            results = dict(zip(checks, pool.map(run, checks.values())))
            resources = usage.result() if usage else None
        if self.last_apply and not self.last_apply["ok"]:
            results["apply"] = {"ok": False, "failures": self.last_apply["failures"]}
        out = {"ok": all(r["ok"] for r in results.values()), "components": results}
        if resources is not None:
            out["resources"] = resources
        return out
