# Seen working

Real runs of Canopy with hosted clients, kept as proof and as a reference for what "working" looks like.

## claude.ai prints a label (2026-11-29)

![claude.ai prints a label through Canopy](claude-ai-label/demo.png)

- **Client:** claude.ai (web), Opus 5.5, a new chat with one custom connector: a Cloudflare MCP server portal whose
  only server is the Canopy front door ([setup](../connect/third-party-ai-tools.md)).
- **Prompt:** "Please print a label that says "Claude was here" on the P-touch." The prompt named no connector,
  tool or skill.
- **What happened:** claude.ai picked the connector by itself, called `search` ("print label on Brother P-touch
  label printer"), then ran the print tool through `call_tool`. The print hub logged the job as done 7 s after it
  was queued. The photo shows the label that came out.
- **Permissions:** the account ran in Manual mode, so the user approved each tool call.

`claude-ai-label/build.py` makes the card from `chat-raw.png` and `sticker.jpg`
(`uv run --with pillow python docs/demos/claude-ai-label/build.py`). The photo is saved without metadata.
