# MCP servers: registry and lifecycle

Status (2026-11-29): step 1 built: `runtime` blocks are validated (`canopy validate`, `apply`), never sent to the
gateway and never cause a re-registration; `GET /v1/servers` and `canopy servers list|check` report ownership,
read-only, through the `resources` component's Docker proxy. Steps 2-4 are design. It sits next to [components](components.md), which manages
Canopy's own optional parts. This page covers the MCP servers an instance fronts.

## Why

Today every upstream MCP server runs all the time. Most of them sit idle waiting for a call, holding a Node or
Python process each. Discovery doesn't need them running: `search`, `read` and `list` answer from the catalogue's
index, and only `call_tool` needs a live server. So a server can stay stopped until something calls it, the
same way skills load only when they are used.

To start and stop servers safely, Canopy has to know exactly which ones belong to it. A lifecycle manager that
guesses ("this container has mcp in its name") will sooner or later stop something that isn't its own.

## 1. The registry: MCP servers as first-class records

The instance's server list (`config/servers.json`) is the registry. Every upstream the instance uses is an entry
in it, and **nothing outside it is ever started, stopped or adopted**. Each entry gains a `runtime` block:

```json
{
  "name": "weather",
  "transport": "streamable_http",
  "url": "http://weather-mcp:3000/mcp",
  "runtime": {
    "kind": "container",          // container | stdio | remote
    "service": "weather-mcp",     // the compose service (kind container)
    "lifecycle": "on_demand",     // always | on_demand | manual
    "idle_minutes": 15,
    "start_timeout_sec": 60
  }
}
```

| `kind` | What Canopy may do |
|---|---|
| `container` | Start and stop the named service's container, only when it carries the ownership labels below. |
| `stdio` | Launch and end the process; the gateway already runs these as child processes. |
| `remote` | Nothing. Health checks only: someone else runs it. |

| `lifecycle` | Meaning |
|---|---|
| `always` | Kept running; restarted if it stops. The default when `runtime` is absent, so today's behaviour is unchanged. |
| `on_demand` | Stopped until called; stopped again after `idle_minutes` without a call. |
| `manual` | Canopy reports its state but never changes it. |

### Ownership

A container is Canopy's to manage only when **both** hold:

1. It is the `service` of a registry entry with `kind: container`.
2. It carries the labels `canopy.instance=<instance id>` and `canopy.server=<entry name>`, set in the compose file
   that defines it. The instance id comes from settings (`CANOPY_INSTANCE`, default the compose project name).

Any mismatch (labels but no entry, an entry but no labels, labels naming another instance) and the manager refuses,
then reports it. Ownership is checked across every container on the host, not only this compose project's: an MCP
server often runs in its own stack. A service name matching more than one container is refused too. Two instances on one host never touch each other's servers. Labels can't be added to a running
container, so adopting an existing server means adding the labels in its compose file and recreating it once.

The orphan check in `canopy watchdog` builds on the same rule. An MCP container with no registry entry is
reported, never stopped.

## 2. The lifecycle manager

It runs in the control API service, which already owns the instance's other operations.

- **Start on call.** When the front door's `call_tool` names a server that is down, it asks the manager to
  `ensure_up(name)`. The manager starts the container (or process), waits for health and an MCP `initialize`,
  then the call goes ahead. Concurrent calls wait on the same start. If `start_timeout_sec` passes, the call fails
  with a clear "server did not start" error.
- **Stop when idle.** A reaper checks every minute. A server with `on_demand` and no call for `idle_minutes` is
  stopped. The last-call time comes from the front door's call records ([observability](#4-observability)).
- **Refresh on start.** After a start, the server's tool list is compared with the index. A change triggers a
  re-index, so search never lags behind a server that was updated while it was stopped.
- **Docker access.** The manager reaches Docker through a socket proxy that allows only container list, inspect,
  start and stop, not create, exec or the raw socket. The proxy can't filter by label, so the ownership rule is
  enforced in the manager and covered by tests.

### What stays `always`

Anything that holds a session, receives events or must answer at once:

- messaging bridges with a linked session;
- home-automation listeners;
- voice;
- print queues;
- the gateway, the catalogue and the front door themselves.

Cold starts cost about 1-5 s for a typical Python or Node server and more for heavy ones. That's fine for chat and
coding agents, but not for voice.

## 3. CLI and API

```
canopy servers list [--json]       # name, kind, lifecycle, state, last call, idle for, RAM, owned (yes / why not)
canopy servers start|stop <name>   # by hand; refuses servers it does not own
canopy servers check               # registry vs running containers: unowned MCP containers, entries with no labels
```

`GET /v1/servers` returns the same rows. `/v1/status` gains the number of servers that are up and their memory use.

## 4. Observability

The lifecycle manager is the first consumer of per-call records (client, origin, server, tool, time, outcome).
These are the subject of a separate observability design. Per-server call counts show which servers should be
`on_demand`, and cold-start times show what that costs.

## Existing tools considered

- **Docker MCP Gateway** starts a server's container when one of its tools is called
  ([docs](https://docs.docker.com/ai/mcp-catalog-and-toolkit/mcp-gateway/)). Its docs don't describe stopping
  idle servers, and adopting it would mean replacing the gateway rather than adding to it.
- **ToolHive** manages MCP servers as containers, from a registry, with a CLI and a Kubernetes operator
  ([docs](https://docs.stacklok.com/toolhive/guides-cli/manage-mcp-servers)). Its docs show no idle scale-to-zero.
- **The gateway (MCPJungle)** has a per-server `session_mode`. `stateless`, the default, opens a new connection
  for each call. How that applies to stdio processes is unverified.

None covers the registry, the ownership rule, idle stop and Canopy's index together. The manager is small (start,
wait, stop, label check), so it is built here. Revisit if one of these gains idle stop.

## Steps

1. `runtime` blocks in the server schema, with validation at `canopy apply`. `canopy servers list` and `check`
   are read-only, and ownership is reported but not acted on.
2. The socket proxy service and the manager: `ensure_up`, by-hand start and stop, and ownership tests.
3. Start on call from the front door, and the reaper. `on_demand` is opt-in per server.
4. Defaults: new servers are `on_demand` unless their entry says otherwise. The watchdog uses the registry.
