"""The waker (src/canopy/waker.py): on_demand servers are registered through it; each request ensures the server
is up (cached), then streams through to the real URL with its headers."""
import json

import httpx
from starlette.testclient import TestClient

from canopy import waker as wk
from canopy.control import server_digest

def streamed(status: int = 200, body: dict | None = None, headers: dict | None = None) -> httpx.Response:
    """A response the waker can stream: httpx treats Response(json=...) as already read."""
    return httpx.Response(status, stream=httpx.ByteStream(json.dumps(body or {}).encode()), headers=headers)


ON_DEMAND = {"name": "news", "transport": "streamable_http", "url": "http://news-mcp:8000/mcp",
             "runtime": {"kind": "container", "service": "news-mcp", "lifecycle": "on_demand"}}


def test_only_on_demand_container_http_servers_go_through_the_waker():
    assert wk.via_waker(ON_DEMAND, "http://waker:8095")["url"] == "http://waker:8095/news"
    assert wk.via_waker(ON_DEMAND, "") == ON_DEMAND                             # no waker configured
    always = {**ON_DEMAND, "runtime": {"kind": "container", "service": "news-mcp"}}
    assert wk.via_waker(always, "http://waker:8095") == always
    stdio = {"name": "s", "transport": "stdio", "command": "x", "runtime": {"kind": "stdio"}}
    assert wk.via_waker(stdio, "http://waker:8095") == stdio
    slash = {**ON_DEMAND, "url": "http://d:3000/mcp/"}
    assert wk.via_waker(slash, "http://waker:8095/")["url"] == "http://waker:8095/news/"


def test_switching_the_waker_on_re_registers():
    assert server_digest(wk.via_waker(ON_DEMAND, "http://waker:8095")) != server_digest(ON_DEMAND)


def test_target_url_keeps_paths_and_queries():
    assert wk.target_url("http://n:8000/mcp", "", "") == "http://n:8000/mcp"
    assert wk.target_url("http://n:8000/mcp/", "/", "") == "http://n:8000/mcp/"
    assert wk.target_url("http://n:8000/mcp", "/x", "a=1") == "http://n:8000/mcp/x?a=1"


def make(tmp_path, servers, api, upstream, env=None, now=None):
    (tmp_path / "servers.json").write_text(json.dumps({"servers": servers, "groups": []}))
    now = now or [0.0]
    w = wk.Waker(config=tmp_path, api_url="http://api", token="life", env=env or {},
                 api_transport=httpx.MockTransport(api), upstream_transport=httpx.MockTransport(upstream),
                 clock=lambda: now[0])
    return TestClient(w.asgi()), now


def test_ensures_then_streams_through_with_headers(tmp_path):
    ensures, seen = [], []

    def api(r):
        ensures.append((r.url.path, r.headers["authorization"]))
        return httpx.Response(200, json={"managed": True, "started": True})

    def upstream(r):
        seen.append((str(r.url), r.headers.get("authorization"), r.read()))
        return streamed(200, {"jsonrpc": "2.0", "id": 1, "result": {}}, {"mcp-session-id": "abc"})
    c, now = make(tmp_path, [ON_DEMAND], api, upstream)
    r = c.post("/news", content=b'{"jsonrpc":"2.0"}', headers={"Authorization": "Bearer upstream-token"})
    assert r.status_code == 200 and r.headers["mcp-session-id"] == "abc"
    assert seen == [("http://news-mcp:8000/mcp", "Bearer upstream-token", b'{"jsonrpc":"2.0"}')]
    assert ensures == [("/v1/servers/news/ensure", "Bearer life")]
    c.post("/news", content=b"{}")
    assert len(ensures) == 1                     # fresh for WAKER_FRESH_SEC
    now[0] += 31
    c.post("/news", content=b"{}")
    assert len(ensures) == 2                     # and reported again, so the reaper sees the activity


def test_a_server_that_does_not_start_is_a_504(tmp_path):
    c, _ = make(tmp_path, [ON_DEMAND], lambda r: httpx.Response(504, json={"error": "news did not start within 60s"}),
                lambda r: streamed())
    r = c.post("/news", content=b"{}")
    assert r.status_code == 504 and "did not start" in r.json()["error"]


def test_a_server_stopped_since_the_last_ensure_is_started_again(tmp_path):
    ensures, calls = [], []

    def upstream(r):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("refused")
        return streamed()
    c, _ = make(tmp_path, [ON_DEMAND], lambda r: (ensures.append(1), httpx.Response(200, json={}))[1], upstream)
    assert c.post("/news", content=b"{}").status_code == 200
    assert len(ensures) == 2 and len(calls) == 2


def test_unknown_and_not_on_demand_are_404(tmp_path):
    always = {**ON_DEMAND, "name": "fx", "runtime": {"kind": "container", "service": "fx"}}
    c, _ = make(tmp_path, [ON_DEMAND, always], lambda r: httpx.Response(200, json={}), lambda r: streamed())
    assert c.post("/fx", content=b"{}").status_code == 404
    assert c.post("/nobody", content=b"{}").status_code == 404


def test_urls_with_variables_need_them_set(tmp_path):
    secret = {**ON_DEMAND, "url": "http://news-mcp:8000/${NEWS_PATH}"}
    c, _ = make(tmp_path, [secret], lambda r: httpx.Response(200, json={}), lambda r: streamed())
    assert c.post("/news", content=b"{}").status_code == 502
    seen = []
    c, _ = make(tmp_path, [secret], lambda r: httpx.Response(200, json={}),
                lambda r: (seen.append(str(r.url)), streamed())[1], env={"NEWS_PATH": "s3cret/mcp"})
    assert c.post("/news", content=b"{}").status_code == 200 and seen == ["http://news-mcp:8000/s3cret/mcp"]
