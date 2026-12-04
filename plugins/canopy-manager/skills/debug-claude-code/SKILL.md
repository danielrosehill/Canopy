---
name: debug-claude-code
description: Work out why Claude Code cannot reach Canopy, or reaches it and misses skills or tools, or calls the wrong tool, by reading the session transcript, the MCP connection and each hop to the server. Use on "Claude Code can't see Canopy", "the gateway tools are missing", "mcp__gateway is gone", "it says there's no skill", "it printed on the wrong printer", "debug Claude Code connectivity".
---

# Debug Claude Code

Claude Code reaches Canopy directly, as an MCP server added at user level by the `canopy-connector` plugin
(`CANOPY_MCP_URL`, `CANOPY_TOKEN`). No ingress or OAuth sits in between, so the hops are: the session's MCP
connection, the network path, the gateway group, then the upstream. Unlike the hosted clients, you can read
everything from the machine: the transcript, the config and the server.

Server-side: `diagnose` (health, sync, missing records). Wrong tool chosen: `references/wrong-tool.md` (plugin root).

## 1. Read the failing session

Transcripts are JSONL at `~/.claude/projects/<cwd with / as ->/<session-id>.jsonl`. The newest file in the project
folder is usually the one. Pull the tool calls and their results:

```bash
f=$(ls -t ~/.claude/projects/<project-folder>/*.jsonl | head -1)
jq -c 'select(.type=="assistant") | .message.content[]? | select(.type=="tool_use") | {name, input}' "$f" | tail -20
jq -c 'select(.type=="user") | .message.content[]? | select(.type=="tool_result") | {id: .tool_use_id, err: .is_error, out: (.content|tostring|.[0:300])}' "$f" | tail -20
```

Note the time (UTC) of the failing call. Then decide which case it is:

- **No Canopy tool in the session at all** (no `mcp__<server>__*` calls, or the agent said the tools are missing):
  step 2.
- **Tools present, search found nothing or the wrong skill:** step 4.
- **A tool was called and failed:** step 5.
- **A tool was called and did the wrong thing** (another site's printer, the wrong account): `references/wrong-tool.md`.

## 2. The session has the server

In the session, `/mcp` lists servers and their state. From a shell:

```bash
claude mcp list                     # connected / failed for each server
claude mcp get <server>             # URL, scope and headers it uses
echo "$CANOPY_MCP_URL"; [ -n "$CANOPY_TOKEN" ] && echo token set
```

| Symptom | Cause and fix |
| --- | --- |
| Server absent | The plugin is not installed, or not at user level: `/plugin` → `canopy-connector`. A project `.mcp.json` with the same name overrides the user one in that folder. |
| `failed` | Network or auth: step 3. After fixing, `/mcp` → reconnect; a running session does not retry on its own. |
| Connected, tools missing in the agent's list | Deferred tools: they exist but need loading (`ToolSearch select:<names>`). Not a fault. |
| Env var empty in the session | Claude Code was started from a shell without it. Set it where the login shell reads it, restart the session. |

## 3. The network path

Run `/canopy-connector:validate`, or its script directly. It proves the path with the session's own URL and token:

```bash
python3 "<canopy-connector>/skills/validate/scripts/validate.py" --probes 0
```

A 401 is the token (`canopy token` on the server prints the right one). A timeout is the route: from this machine,
`curl -m 5 "$CANOPY_MCP_URL"` should answer at once with an HTTP status, not hang. On a VPN or tailnet, check the
machine is on it.

## 4. Retrieval

Call `catalogue__health` from the session, then `catalogue__search` with the task in the user's own words. If the
skill exists and does not come back, that is a catalogue problem, not a connection one: `diagnose`.

The prompt hook (`CANOPY_HOOK`) names skills only on a confident match; silence from it is not a failure.

## 5. A tool call failed

Read the error in the transcript, then the server's logs at that time:

```bash
canopy compose logs --since 30m gateway | grep -i -E 'error|<tool name>'
```

An error about a device or upstream (unreachable, refused, timeout) comes from the server behind the tool. Before
debugging that device, confirm it is the one the user meant: an agent that picked a look-alike tool reports the
look-alike's failure faithfully (`references/wrong-tool.md`, step 1).

## 6. Finish

Report which hop failed, what you changed, and the test that now passes. Record it where the deployment keeps its
notes.
