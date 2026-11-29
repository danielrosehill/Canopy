"""The waker: start an on_demand MCP server on its first request, from any client (docs/mcp-lifecycle.md).

Compose service `waker` (component `lifecycle`). For a `servers.json` entry with `runtime.lifecycle: on_demand`,
`canopy apply` registers the gateway upstream at `<CANOPY_WAKER_URL>/<name>` instead of the server's own URL
(`via_waker`). Every request the gateway sends there, from whichever client (front door, voice, agents, a coding
agent on the gateway directly), first asks the API to ensure the server is up (`POST /v1/servers/{name}/ensure`,
CANOPY_LIFECYCLE_TOKEN), then is streamed through to the real URL, headers and all. The ensure doubles as the
activity record the idle reaper reads, so a server in use is never stopped.

The waker has no Docker access and holds no admin token. Settings: CANOPY_CONFIG (servers.json), CANOPY_API_URL,
CANOPY_LIFECYCLE_TOKEN, WAKER_HOST, WAKER_PORT (8095), WAKER_FRESH_SEC (how long a good ensure is trusted, 30).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from .lifecycle import runtime_of

CONFIG = Path(os.environ.get("CANOPY_CONFIG", "/config"))
API_URL = os.environ.get("CANOPY_API_URL", "http://api:8090")
LIFECYCLE_TOKEN = os.environ.get("CANOPY_LIFECYCLE_TOKEN", "")
FRESH_SEC = float(os.environ.get("WAKER_FRESH_SEC", "30"))
HOP_HEADERS = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "te", "trailer",
               "upgrade", "proxy-authorization", "proxy-connection"}
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
log = logging.getLogger("canopy.waker")


def via_waker(server: dict, waker_url: str) -> dict:
    """What to register on the gateway: an on_demand container server goes through the waker. Anything else,
    or no waker configured, is registered as it is."""
    rt = runtime_of(server)
    if not waker_url or not rt or rt.get("lifecycle") != "on_demand" or rt.get("kind") != "container":
        return server
    if server.get("transport") != "streamable_http" or not server.get("url"):
        return server
    slash = "/" if server["url"].endswith("/") else ""
    return {**server, "url": f"{waker_url.rstrip('/')}/{server['name']}{slash}"}


def target_url(url: str, rest: str, query: str) -> str:
    base = url.rstrip("/") + rest if rest else url
    return base + (f"?{query}" if query else "")


class Waker:
    def __init__(self, config: Path = CONFIG, api_url: str = API_URL, token: str = LIFECYCLE_TOKEN,
                 env: dict[str, str] | None = None, api_transport: httpx.AsyncBaseTransport | None = None,
                 upstream_transport: httpx.AsyncBaseTransport | None = None, clock=time.monotonic):
        self.config, self.env, self.clock = config, env if env is not None else dict(os.environ), clock
        self.api = httpx.AsyncClient(base_url=api_url, timeout=150, transport=api_transport,
                                     headers={"Authorization": f"Bearer {token}"})
        self.upstream = httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10), transport=upstream_transport)
        self.fresh: dict[str, float] = {}

    def url_of(self, name: str) -> str | None:
        """The real URL of an on_demand entry, read fresh each time (servers.json is small), ${VAR}s filled."""
        try:
            doc = json.loads((self.config / "servers.json").read_text())
        except (OSError, ValueError):
            return None
        for s in doc.get("servers", []):
            if isinstance(s, dict) and s.get("name") == name and (runtime_of(s) or {}).get("lifecycle") == "on_demand":
                url = s.get("url") or ""
                missing = [v for v in _VAR.findall(url) if v not in self.env]
                if missing:
                    raise LookupError(f"{name}: {', '.join(missing)} not set in the waker")
                return _VAR.sub(lambda m: self.env[m[1]], url)
        return None

    async def ensure(self, name: str, force: bool = False) -> None:
        if not force and self.fresh.get(name, 0) > self.clock():
            return
        r = await self.api.post(f"/v1/servers/{name}/ensure")
        if r.status_code == 504:
            raise TimeoutError(r.json().get("error", f"{name} did not start"))
        r.raise_for_status()
        self.fresh[name] = self.clock() + FRESH_SEC

    async def handle(self, request: Request):
        name, rest = request.path_params["name"], request.path_params.get("rest", "")
        rest = f"/{rest}" if rest or request.url.path.endswith("/") else ""
        try:
            url = self.url_of(name)
        except LookupError as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        if url is None:
            return JSONResponse({"error": f"{name} is not an on_demand server"}, status_code=404)
        try:
            await self.ensure(name)
        except TimeoutError as e:
            return JSONResponse({"error": str(e)}, status_code=504)
        except httpx.HTTPError as e:
            log.warning("ensure %s: %r; trying the server anyway", name, e)
        body = await request.body()
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_HEADERS}
        target = target_url(url, rest, request.url.query)
        for attempt in (1, 2):
            req = self.upstream.build_request(request.method, target, headers=headers, content=body)
            try:
                resp = await self.upstream.send(req, stream=True)
                break
            except httpx.ConnectError:
                if attempt == 2:
                    return JSONResponse({"error": f"{name} is not reachable"}, status_code=502)
                self.fresh.pop(name, None)   # it was stopped since: start it again
                try:
                    await self.ensure(name, force=True)
                except (TimeoutError, httpx.HTTPError) as e:
                    return JSONResponse({"error": f"{name}: {e}"}, status_code=504)
        out = {k: v for k, v in resp.headers.items() if k.lower() not in HOP_HEADERS}   # raw bytes: encoding stays
        return StreamingResponse(resp.aiter_raw(), status_code=resp.status_code, headers=out,
                                 background=BackgroundTask(resp.aclose))

    def asgi(self) -> Starlette:
        methods = ["GET", "POST", "DELETE", "PUT", "PATCH", "OPTIONS"]

        async def health(_: Request) -> JSONResponse:
            return JSONResponse({"ok": True})
        return Starlette(routes=[Route("/health", health),
                                 Route("/{name}", self.handle, methods=methods),
                                 Route("/{name}/{rest:path}", self.handle, methods=methods)])


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    uvicorn.run(Waker().asgi(), host=os.environ.get("WAKER_HOST", "0.0.0.0"),
                port=int(os.environ.get("WAKER_PORT", "8095")), log_level="warning")


if __name__ == "__main__":
    main()
