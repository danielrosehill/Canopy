# Components

Status (2026-11-29): step 1 built (definition files and `canopy components list`). The rest is design. Today the optional parts of the stack are compose
profiles (README, "Profiles"). This page promotes them to a first-class construct: a menu you can
list, add and remove, with live resource use per component.

MCP servers themselves (registry, start on call, idle stop) are designed in [MCP lifecycle](mcp-lifecycle.md).

## What a component is

A named, optional set of containers with a definition file. It is JSON, because the CLI uses the
Python standard library only:

```json
// components/<name>/component.json
{
  "name": "voice",
  "summary": "Voice front end for tool groups, on Pipecat",
  "tier": "built-in",
  "profile": "voice",
  "services": ["voice"],
  "needs": {"secrets": ["ANTHROPIC_API_KEY", "CANOPY_POLICY_TOKEN"], "components": []},
  "ram_estimate_mb": 150,
  "tested": true,
  "docs": "docs/voice.md"
}
```

`profile` is the compose profile it switches on (`null` for `core`, which is always on). `needs.secrets`
are names only, checked for a value in the env files compose reads. `tests/test_components.py` fails CI
when a shipped definition and `compose.yaml` disagree, or a profiled service belongs to no component.

## Tiers

| Tier | Ships in | Maintained by | Example |
|---|---|---|---|
| `built-in` | This repo, with images we publish and CI tests | Canopy | `voice`, `agents`, `ui`, `google-workspace`, `search`, `storage`, `tunnel`, `tailnet` |
| `suggested` | This repo as a documented recipe that pulls an **upstream** image | Upstream; we keep the recipe working | A Wyoming speech-to-text server; a Home Assistant wake-word satellite |
| `local` | The deployment's own overlay, never this repo | The deployment | Anything specific to one install: its own models, proxies, agents |

Rules:

- The core image never grows for a component. Each component brings its own containers.
- A component belongs in this repo only if it builds on Canopy's own interfaces (tool groups,
  tokens, memory, the API) and can be switched off or swapped without changing core.
- Built-in and suggested components never carry defaults that point at a real service, and never
  carry keys. Secrets are named in `needs.secrets`. Their values live in the deployment's secrets
  file or secret manager.
- An overlay registers `local` components in the same format, under `components/<name>/component.json` in the agent data or overlay. They show
  in the menu and in resource use like any other component.

## CLI

```
canopy components list [--json]     # name, tier, on/off, tested, RAM estimate, missing secrets (built)
canopy components add <name>        # check needs, switch the profile on, bring the services up
canopy components remove <name>     # stop its services and switch the profile off (data is kept)
```

`add` refuses when a needed secret or component is missing, and says which one.

## Resource use

`GET /v1/status` gains a `resources` block, read from Docker through a read-only socket proxy:

```json
{"resources": {
  "total": {"mem_mb": 800, "cpu_pct": 3.1, "host_mem_mb": 16000},
  "components": {
    "core":  {"mem_mb": 690, "services": {"api": 100, "toolbox": 75, "db": 150}},
    "voice": {"mem_mb": 110, "services": {"voice": 110}}
  }
}}
```

Containers are grouped by their compose service and the component that owns it. A container no
component claims is listed under `unclaimed`. The UI shows the same data as a pane.

## Planned built-in: `agents`

Webhook and scheduled agents on [Agno AgentOS](https://github.com/agno-agi/agno) (Apache-2.0), as its
own container:

- Each agent is a Python module, mounted from the overlay. None ship here except an example.
- Each agent gets its own gateway group and token, so it sees only the tools it is given.
- Models are reached through any OpenAI-compatible endpoint the deployment configures.
- Runs are traced to the stack's Postgres.

## Build order

1. Definition files for the existing profiles, plus `canopy components list`.
2. `resources` in `/v1/status`.
3. `add` / `remove`.
4. The `agents` component.
5. The UI pane.
