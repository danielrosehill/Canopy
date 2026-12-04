import asyncio
import time

import pytest

from canopy import gateway as gw


def test_parse_plain_and_sse():
    assert gw.parse_mcp_response('{"id": 1}') == {"id": 1}
    assert gw.parse_mcp_response('event: message\ndata: {"id": 2}\n\n') == {"id": 2}
    assert gw.parse_mcp_response("") is None


def test_parse_skips_a_notification_ahead_of_the_response():
    """mcp-go sends tools/list_changed on a session's next reply after a server is registered."""
    stream = ('event: message\ndata: {"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n\n'
              'event: message\ndata: {"jsonrpc":"2.0","id":7,"result":{"content":[]}}\n\n')
    assert gw.parse_mcp_response(stream, 7) == {"jsonrpc": "2.0", "id": 7, "result": {"content": []}}
    assert gw.parse_mcp_response(stream)["id"] == 7


def test_a_reply_without_a_result_is_an_error(monkeypatch):
    c = gw.McpClient("http://gateway/mcp")
    monkeypatch.setattr(c, "_connect", lambda: "s")

    class R:
        status_code = 200
        text = 'data: {"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n\n'

        def raise_for_status(self):
            pass
    monkeypatch.setattr(c, "_post", lambda body, session: R())
    with pytest.raises(RuntimeError, match="no result"):
        c.call("catalogue__sync")


def test_the_toolbox_will_not_call_an_admin_tool(monkeypatch):
    import asyncio

    from canopy import toolbox
    monkeypatch.setattr(toolbox._client, "call", lambda *a: pytest.fail("reached the gateway"))
    for name in ("catalogue__embed", "mcp__canopy__catalogue__sync"):
        assert "control API" in asyncio.run(toolbox.call_tool(name, {"dry_run": False}))[0].text


def test_the_toolbox_does_not_list_an_admin_tool(monkeypatch):
    from canopy import toolbox
    monkeypatch.setattr(toolbox._client, "tools", lambda: [{"name": "catalogue__embed"}, {"name": "a__b"}])
    toolbox._cache.update(tools=None, at=0.0)
    assert [t["name"] for t in toolbox._all_tools()] == ["a__b"]
    toolbox._cache.update(tools=None, at=0.0)


def test_describe_tools_reads_the_gateway_fresh_not_the_cache(monkeypatch):
    # After `canopy refresh`, describe_tools kept serving the old description for up to
    # TOOLBOX_CACHE_TTL (2026-12-04). It must re-read; list_tools may stay cached.
    import json
    from canopy import toolbox
    toolbox._cache.update(tools=[{"name": "a__b", "description": "old"}], at=time.time())
    monkeypatch.setattr(toolbox._client, "tools", lambda: [{"name": "a__b", "description": "new"}])
    out = json.loads(asyncio.run(toolbox.describe_tools(["a__b"])))
    assert out[0]["description"] == "new"
    toolbox._cache.update(tools=None, at=0.0)


def test_describe_tools_falls_back_to_the_cache_when_the_gateway_is_down(monkeypatch):
    import json
    from canopy import toolbox
    toolbox._cache.update(tools=[{"name": "a__b", "description": "cached"}], at=time.time())
    def down():
        raise ConnectionError("gateway down")
    monkeypatch.setattr(toolbox._client, "tools", down)
    out = json.loads(asyncio.run(toolbox.describe_tools(["a__b"])))
    assert out[0]["description"] == "cached"
    toolbox._cache.update(tools=None, at=0.0)

