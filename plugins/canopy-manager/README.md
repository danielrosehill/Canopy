# Canopy manager

Skills for setting up and running a [Canopy](https://github.com/danielrosehill/Canopy) server.
Deploy it where the server runs. Its skills would cost context in every session, so on a client,
add it only while setting up, then remove it:

```
/plugin marketplace add danielrosehill/Canopy
/plugin install canopy-manager@canopy
```

Everyday use needs only [`canopy-connector`](../canopy-connector/README.md). A server indexes this
plugin, so its skills can still be found by search from any client.

Hosted clients: `test-chatgpt` and `test-claude-ai` check reach, retrieval accuracy and use (`scripts/front_probe.py`
is the server baseline); `debug-chatgpt` and `debug-claude-ai` find why one fails, and `debug-claude-code` does the same for Claude Code. Setup:
[docs/connect/third-party-ai-tools.md](../../docs/connect/third-party-ai-tools.md).
