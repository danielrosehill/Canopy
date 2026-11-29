# Agents

The `agents` component runs webhook and scheduled agents on [Agno AgentOS](https://github.com/agno-agi/agno)
(Apache-2.0), in its own container. Canopy ships the runtime and an example. Your agents are Python modules that
you keep in your own repositories, and the runtime mounts them when it starts. None of your agents' code goes
into this repository.

Status (2026-11-29): built, tested in CI against `agno` 3.2.1.

## How it works

```
POST /hooks/<name>  ──>  your agent module's router  ──>  agno Agent
                                                          ├─ model: any OpenAI-compatible endpoint (OpenRouter by default)
                                                          └─ tools: Canopy MCP, with this agent's own token
```

- On start, every subfolder of `/agents` that holds an `agent.py` is loaded as one agent, named after the folder
  (lowercase letters, digits, hyphens). `agent.py` may sit at the top of the folder or in `agent/`, so you can
  mount an agent's whole repository. That folder is imported as a package, so relative imports work.
- If an agent fails to load, the error is logged and listed in `/v1/agents/status`. The other agents still load.
- AgentOS serves its own API as well (`/agents`, `/agents/{id}/runs`, sessions, and its MCP server if switched on).
- Sessions and runs are stored in SQLite in the state volume by default, or in Postgres if `AGENTS_DB_URL` is set.

## The agent module

```python
# <agents folder>/my-agent/agent.py
from agno.agent import Agent
from fastapi import APIRouter, Form

def build(ctx):                       # required: return the agent
    return Agent(name="my-agent", model=ctx.model(), tools=[ctx.canopy_tools()],
                 instructions="...", telemetry=False)

def router(ctx, agent):               # optional: mounted at /hooks/my-agent
    r = APIRouter()
    @r.post("")
    async def run(text: str = Form(...)):
        out = await agent.arun(text)
        return {"run_id": out.run_id, "reply": out.content}
    return r
```

`agents/examples/echo/` is a working copy of this.

`ctx` gives the module:

| | |
|---|---|
| `ctx.name`, `ctx.root` | The agent's name and the folder holding `agent.py` (mounted read-only) |
| `ctx.data_dir` | A writable folder for this agent only |
| `ctx.setting("KEY")`, `ctx.require("KEY")` | `<NAME>_KEY` from the environment (`my-agent` reads `MY_AGENT_KEY`) |
| `ctx.model(id=None)` | A chat model. The id is the argument, else `<NAME>_MODEL`, else `AGENTS_DEFAULT_MODEL`. The key is `<NAME>_MODEL_API_KEY`, else `AGENTS_MODEL_API_KEY` |
| `ctx.canopy_tools()` | Canopy MCP for the agent's own gateway group: `AGENTS_CANOPY_MCP_URL` with `{group}` replaced by `<NAME>_CANOPY_GROUP` (default `agent_<name>`), or `<NAME>_CANOPY_MCP_URL`. Sends `<NAME>_CANOPY_TOKEN` as a bearer token when set |
| `ctx.db` | The runtime's agno database |

Give each agent its own gateway group, with only the tools and memory namespaces it needs, and its own token
for that group ([customising](customising.md)). Then a prompt-injected agent can reach only what its group
allows.

## Security

- AgentOS requires `OS_SECURITY_KEY` (set it from `AGENTS_SECURITY_KEY`) as a bearer token on **every** route
  except `/health`, hook routes included. The runtime refuses to start without it, unless `AGENTS_ALLOW_NO_KEY=1`
  is set for a local test.
- One key covers every agent on the runtime. If different callers must reach different agents, run a second
  runtime, or put a gateway in front that checks per-path credentials.
- The port binds to `127.0.0.1` by default (`CANOPY_AGENTS_BIND`). To reach it from outside, put an
  authenticating proxy or tunnel in front, for example Cloudflare Access with a service token.
- Agno's own telemetry is off (`telemetry=False`) for the runtime, and the example passes it to its agent too. Do
  the same in your agents.

## Setup

1. Put your agents in a folder, one subfolder each: for example, clone each agent's repository into
   `$CANOPY_DATA/agents/<name>`. That is the default mount, and `CANOPY_AGENTS_DIR` changes it.
2. Add to `secrets.env`:

   ```
   AGENTS_SECURITY_KEY=<long random string>
   AGENTS_CANOPY_MCP_URL=http://gateway:8080/v0/groups/{group}/mcp   # {group} = each agent's own group
   AGENTS_DEFAULT_MODEL=<provider/model>
   MY_AGENT_MODEL_API_KEY=...                      # one model key per agent keeps spend separate
   MY_AGENT_CANOPY_TOKEN=...                       # if your gateway requires auth (enterprise mode)
   ```

   The container sees all of `secrets.env`. With an overlay, pass the names through in your
   `compose.override.yaml` instead.
3. `clients/canopy components add agents` (or add `agents` to `COMPOSE_PROFILES`), then `clients/canopy up`.
4. Check: `curl -H "Authorization: Bearer $AGENTS_SECURITY_KEY" http://127.0.0.1:8798/v1/agents/status`.

After you change an agent's code, pull its folder and restart the container (`docker compose restart agents`).

## Settings

| Variable | Default | |
|---|---|---|
| `AGENTS_SECURITY_KEY` | none (required) | Bearer key for every route except `/health` |
| `AGENTS_CANOPY_MCP_URL` | none | Canopy MCP URL for `ctx.canopy_tools()`; `{group}` becomes the agent's group |
| `AGENTS_DEFAULT_MODEL` | none | Model id when an agent sets none |
| `AGENTS_MODEL_BASE_URL` | `https://openrouter.ai/api/v1` | Any OpenAI-compatible endpoint |
| `AGENTS_DB_URL` | SQLite in the state volume | `postgresql+psycopg://...` for Postgres |
| `AGENTS_TRACING`, `AGENTS_SCHEDULER` | off | AgentOS tracing and its cron scheduler |
| `CANOPY_AGENTS_DIR` | `$CANOPY_DATA/agents` | Folder mounted read-only at `/agents` |
| `CANOPY_AGENTS_BIND`, `CANOPY_AGENTS_PORT` | `127.0.0.1`, `8798` | Published address |

The image includes `ffmpeg`, `pandoc` and WeasyPrint, so agents can convert uploaded audio and render replies to
EPUB or PDF without extra packages.

## Dependencies worth knowing

Agno's `MCPTools` needs `fastmcp` 4.x, and `agno.db.postgres` needs `greenlet`. Both are pinned in
`agents/pyproject.toml`. Without them, MCP tools fail at connect time and Postgres storage fails on import.
