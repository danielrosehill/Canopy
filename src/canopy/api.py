"""The control API. Skills, the `canopy` CLI and the seed are all clients of this.

Every route except /health needs the API token. That token is separate from the gateway's
identities, and is required in development mode too. See docs/design.md.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import scheduler as sched
from .backup import BackupError, Backups
from . import store
from .control import Control, ControlError, write_secret
from .embedder import Embedder, EmbedError
from .lifecycle import LifecycleError, Manager, Registry
from . import memory as mem
from .resources import Resources
from .storage import DEFAULT_EXPIRES, MAX_BYTES, Storage
from .usercontext import ContextError, UserContext

API_DIR = Path(os.environ.get("CANOPY_API_DIR", "/api"))
PORT = int(os.environ.get("CANOPY_API_PORT", "8090"))


POLICY_PATH = re.compile(r"/v1/gateway/groups/[^/]+/policy")
ENSURE_PATH = re.compile(r"/v1/servers/[^/]+/ensure")

CATALOGUE_URL = os.environ.get("CATALOGUE_URL", "http://catalogue:3000")


def load_token(api_dir: Path = API_DIR) -> str:
    """CANOPY_API_TOKEN if set. Otherwise one is made on first start and kept."""
    token = os.environ.get("CANOPY_API_TOKEN", "")
    if token:
        return token
    path = api_dir / "token"
    if not (path.exists() and path.read_text().strip()):
        write_secret(path, secrets.token_urlsafe(32))
    return path.read_text().strip()


class RequireToken(BaseHTTPMiddleware):
    """The API token opens every route. CANOPY_POLICY_TOKEN, if set, opens only the read-only
    group policy routes, for a client that enforces confirmation and should hold nothing more.
    CANOPY_LIFECYCLE_TOKEN, if set, opens only `POST /v1/servers/{name}/ensure`: the waker holds it to
    start a stopped server on its first request (docs/mcp-lifecycle.md)."""

    def __init__(self, app, token: str, policy_token: str = "", lifecycle_token: str = ""):
        super().__init__(app)
        self.token = token.encode()
        self.policy_token = policy_token.encode()
        self.lifecycle_token = lifecycle_token.encode()

    async def dispatch(self, request: Request, call_next):
        if request.url.path != "/health":
            given = request.headers.get("authorization", "").removeprefix("Bearer ").strip().encode()
            policy = (self.policy_token and request.method == "GET" and POLICY_PATH.fullmatch(request.url.path)
                      and hmac.compare_digest(given, self.policy_token))
            ensure = (self.lifecycle_token and request.method == "POST" and ENSURE_PATH.fullmatch(request.url.path)
                      and hmac.compare_digest(given, self.lifecycle_token))
            if not policy and not ensure and not hmac.compare_digest(given, self.token):
                return JSONResponse({"error": "missing or wrong API token"}, status_code=401)
        return await call_next(request)


def create_app(control: Control, token: str, embedder: Embedder | None = None,
               scheduler: sched.Scheduler | None = None, storage: Storage | None = None,
               backups: Backups | None = None, context: UserContext | None = None,
               memory: mem.Memories | None = None) -> Starlette:
    embedder = embedder or Embedder(primary="", fallback="")
    catalogue = httpx.AsyncClient(base_url=CATALOGUE_URL, timeout=60)   # shared: one pool, not one per request

    @asynccontextmanager
    async def lifespan(_):
        yield
        await catalogue.aclose()

    def need_storage() -> Storage:
        if storage is None:
            raise ControlError(503, "storage is not set up")
        return storage

    async def stage(request: Request) -> JSONResponse:
        """The body is the file. `name` is required; `bucket`, `audience` and `expires` are not."""
        q, s = request.query_params, need_storage()
        if not q.get("name"):
            raise ControlError(400, "needs `name`")
        try:
            expires = int(q.get("expires", DEFAULT_EXPIRES))
        except ValueError:
            raise ControlError(400, "`expires` is a number of seconds") from None
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > MAX_BYTES:
                raise ControlError(413, f"over the {MAX_BYTES // 2**20} MB limit, CANOPY_STAGE_MAX_MB")
        return await run(request, s.stage, bytes(data), q["name"], q.get("bucket"),
                         q.get("audience", "remote"), expires, request.headers.get("content-type"),
                         status=201)

    async def list_buckets(request: Request) -> JSONResponse:
        return await run(request, need_storage().buckets)

    def need_scheduler() -> sched.Scheduler:
        if scheduler is None:
            raise ControlError(503, "the scheduler is not running")
        return scheduler

    async def list_jobs(request: Request) -> JSONResponse:
        return await run(request, need_scheduler().listing)

    async def job_runs(request: Request) -> JSONResponse:
        return await run(request, need_scheduler().runs, request.path_params["name"])

    def start_job(name: str, follow: bool = True) -> JSONResponse:
        s = need_scheduler()
        if name not in s.actions or name not in s.jobs():
            raise ControlError(404, f"no such job: {name}")
        if s.running(name):
            raise ControlError(409, f"{name} is already running: poll /v1/jobs/{name}/runs")
        threading.Thread(target=s.run, args=(name, follow), daemon=True).start()
        return JSONResponse({"job": name, "requested": True}, status_code=202)

    async def run_job(request: Request) -> JSONResponse:
        """Starts the job and returns: a sync can take minutes. Poll /v1/jobs/{name}/runs."""
        return start_job(request.path_params["name"])

    def need_backups() -> Backups:
        if backups is None:
            raise ControlError(503, "backups are not set up")
        return backups

    async def list_backups(request: Request) -> JSONResponse:
        return await run(request, need_backups().snapshots)

    async def backup_config(request: Request) -> JSONResponse:
        return await run(request, need_backups().describe)

    async def backup_plan(request: Request) -> JSONResponse:
        return await run(request, need_backups().plan)

    async def run_backup(request: Request) -> JSONResponse:
        """`backup-data` alone. `canopy update` restarts the stack next, which would cut off a restore-test."""
        need_backups().describe()
        return start_job("backup-data", follow=False)

    def need_context() -> UserContext:
        if context is None:
            raise ContextError(503, "the context store is not set up")
        return context

    async def context_list(request: Request) -> JSONResponse:
        return await run(request, need_context().listing)

    async def context_read(request: Request) -> JSONResponse:
        pp = request.path_params
        return await run(request, need_context().read, pp["kind"], pp["name"])

    async def context_write(request: Request) -> JSONResponse:
        """JSON {"text": markdown, "description": optional}. Text without frontmatter needs `description`."""
        pp, doc = request.path_params, await body(request)
        if extra := set(doc) - {"text", "description"}:
            raise ControlError(400, f"unknown fields: {sorted(extra)}")
        if not isinstance(doc.get("text"), str):
            raise ControlError(400, "needs `text`, the markdown")
        return await run(request, need_context().write, pp["kind"], pp["name"], doc["text"], doc.get("description"))

    async def context_delete(request: Request) -> JSONResponse:
        pp = request.path_params
        return await run(request, need_context().delete, pp["kind"], pp["name"])

    async def context_push(request: Request) -> JSONResponse:
        return await run(request, need_context().push)

    async def body(request: Request) -> dict:
        try:
            doc = await request.json()
        except ValueError:
            raise ControlError(400, "the body must be JSON") from None
        if not isinstance(doc, dict):
            raise ControlError(400, "the body must be a JSON object")
        return doc

    def need_memory() -> mem.Memories:
        if memory is None:
            raise ControlError(503, "memory is off: add the `memory` component (COMPOSE_PROFILES)")
        return memory

    def int_param(request: Request, name: str, default: int) -> int:
        try:
            return int(request.query_params.get(name, default))
        except ValueError:
            raise ControlError(400, f"`{name}` is a whole number") from None

    async def memory_stats(request: Request) -> JSONResponse:
        return await run(request, need_memory().stats)

    async def memory_namespaces(request: Request) -> JSONResponse:
        return await run(request, need_memory().list_namespaces)

    async def memory_list(request: Request) -> JSONResponse:
        m = need_memory()
        reply = await run_in_threadpool(m.list_memories, request.path_params["name"],
                                        int_param(request, "limit", 100), int_param(request, "offset", 0))
        if isinstance(reply, str):
            raise ControlError(404, reply)
        return JSONResponse(reply)

    async def memory_export(request: Request) -> Response:
        """The readable copy, one namespace or all: JSONL (the import format) or Markdown."""
        m, q = need_memory(), request.query_params
        fmt, ns = q.get("format", "jsonl"), q.get("namespace") or None
        if fmt not in ("jsonl", "md"):
            raise ControlError(400, "`format` is jsonl or md")
        names = await run_in_threadpool(m.namespaces)
        if ns is not None and ns not in names:
            raise ControlError(404, f"no namespace {ns!r}")

        def build() -> str:
            if fmt == "md":
                return "\n\n".join(m.markdown(n, names[n]) for n in ([ns] if ns else names))
            return "".join(json.dumps(r, ensure_ascii=False) + "\n"
                           for r in m.records(ns, q.get("embeddings") == "true"))
        return Response(await run_in_threadpool(build),
                        media_type="text/markdown" if fmt == "md" else "application/x-ndjson")

    def health(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    def status(_: Request) -> JSONResponse:
        return JSONResponse(control.status())

    def list_servers(_: Request) -> JSONResponse:
        return JSONResponse(control.gateway().servers())

    def registry(_: Request) -> JSONResponse:
        """The registry and who owns what (docs/mcp-lifecycle.md). Read-only."""
        if control.registry is None:
            raise ControlError(503, "the registry is not set up")
        try:
            report = control.registry()
        except httpx.ConnectError as e:
            raise ControlError(503, f"no Docker socket proxy (component `resources`): {e}") from None
        if control.manager is not None:
            control.manager.annotate(report["servers"])
        return JSONResponse(report)

    def lifecycle(action: str):
        def handler(request: Request) -> JSONResponse:
            if control.manager is None:
                raise ControlError(503, "the lifecycle manager is not set up")
            name = request.path_params["name"]
            try:
                return JSONResponse(getattr(control.manager, action)(name))
            except LifecycleError as e:
                raise ControlError(e.status, str(e)) from None
            except httpx.ConnectError as e:
                raise ControlError(503, f"no Docker proxy (components `resources` and `lifecycle`): {e}") from None
        return handler

    def list_groups(_: Request) -> JSONResponse:
        return JSONResponse(control.gateway().groups())

    def list_tools(_: Request) -> JSONResponse:
        return JSONResponse(control.gateway().tools())

    async def add_server(request: Request) -> JSONResponse:
        doc = await body(request)
        replace = request.query_params.get("replace") == "true"
        return await run(request, control.add_server, doc, replace, status=201)

    async def remove_server(request: Request) -> JSONResponse:
        return await run(request, control.remove_server, request.path_params["name"])

    async def set_group(request: Request) -> JSONResponse:
        doc = await body(request)
        doc["name"] = request.path_params["name"]
        return await run(request, control.set_group, doc)

    def group_policy(request: Request) -> JSONResponse:
        return JSONResponse(control.group_policy(request.path_params["name"]))

    async def remove_group(request: Request) -> JSONResponse:
        return await run(request, control.remove_group, request.path_params["name"])

    async def validate(request: Request) -> JSONResponse:
        return await run(request, control.validate)

    async def diff(request: Request) -> JSONResponse:
        return await run(request, control.diff)

    async def hubs(request: Request) -> JSONResponse:
        return await run(request, control.hubs)

    async def enable_server(request: Request) -> JSONResponse:
        return await run(request, control.set_server_enabled, request.path_params["name"], True)

    async def disable_server(request: Request) -> JSONResponse:
        return await run(request, control.set_server_enabled, request.path_params["name"], False)

    async def refresh_server(request: Request) -> JSONResponse:
        return await run(request, control.refresh_server, request.path_params["name"])

    async def enable_tool(request: Request) -> JSONResponse:
        return await run(request, control.set_tool_enabled, request.path_params["name"], True)

    async def disable_tool(request: Request) -> JSONResponse:
        return await run(request, control.set_tool_enabled, request.path_params["name"], False)

    async def list_marketplaces(request: Request) -> JSONResponse:
        return await run(request, control.marketplaces)

    async def add_marketplace(request: Request) -> JSONResponse:
        return await run(request, control.add_marketplace, await body(request), status=201)

    async def remove_marketplace(request: Request) -> JSONResponse:
        return await run(request, control.remove_marketplace, request.path_params["name"])

    async def catalogue_sync(request: Request) -> JSONResponse:
        doc = await body(request) if await request.body() else {}
        return await run(request, control.catalogue_sync, doc, status=202)

    async def read_record(request: Request) -> JSONResponse:
        return await run(request, control.read_record, request.path_params["id"])

    async def embeddings_pending(request: Request) -> JSONResponse:
        return await run(request, control.embed_state)

    async def embeddings_run(request: Request) -> JSONResponse:
        return await run(request, control.embed_state, True, status=202)

    def read_config(_: Request) -> JSONResponse:
        return JSONResponse(control.read_config())

    async def apply(request: Request) -> JSONResponse:
        return await run(request, control.apply)

    def agent_token(_: Request) -> JSONResponse:
        return JSONResponse({"token": control.agent_token(), "mode": control.mode})

    async def embeddings(request: Request) -> JSONResponse:
        doc = await body(request)
        texts = doc.get("input")
        texts = [texts] if isinstance(texts, str) else texts
        if not isinstance(doc.get("model"), str) or not isinstance(texts, list) or not texts:
            raise ControlError(400, "needs `model` and `input`")
        try:
            reply = await run_in_threadpool(embedder.embed, doc["model"], texts)
        except EmbedError as e:
            raise ControlError(e.status, str(e)) from None
        return JSONResponse(reply)

    async def forward(request: Request, path: str, timeout: float) -> Response:
        """Hand the body to the catalogue as it is. An unreachable catalogue is a 502 that says so."""
        try:
            r = await catalogue.post(path, content=await request.body(), timeout=timeout,
                                     headers={"Content-Type": "application/json"})
        except httpx.HTTPError as e:
            raise ControlError(502, f"catalogue: {type(e).__name__}: {e}") from None
        return Response(r.content, status_code=r.status_code, media_type="application/json")

    async def skills_mcp(request: Request) -> Response:
        """The MCP Skills extension, forwarded to the catalogue. The gateway rejects these methods."""
        return await forward(request, "/skills", 60)

    async def search(request: Request) -> Response:
        """The catalogue's search pipeline, for anything that is not an MCP client."""
        return await forward(request, "/search", 30)

    async def run(_: Request, fn, *args, status: int = 200) -> JSONResponse:
        return JSONResponse(await run_in_threadpool(fn, *args), status_code=status)

    async def control_error(_: Request, e: ControlError) -> JSONResponse:
        return JSONResponse({"error": str(e)}, status_code=e.status)

    async def context_error(_: Request, e: ContextError) -> JSONResponse:
        return JSONResponse({"error": str(e)}, status_code=e.status)

    async def backup_error(_: Request, e: BackupError) -> JSONResponse:
        return JSONResponse({"error": str(e)}, status_code=409)

    async def gateway_error(_: Request, e: httpx.HTTPError) -> JSONResponse:
        return JSONResponse({"error": f"gateway: {e}"}, status_code=502)

    async def unexpected(_: Request, e: Exception) -> JSONResponse:
        """Every reply is JSON with `error`, a fault in Canopy too, so clients have one shape to read."""
        return JSONResponse({"error": f"internal: {type(e).__name__}: {str(e)[:300]}"}, status_code=500)

    return Starlette(routes=[
        Route("/health", health),
        Route("/v1/status", status),
        Route("/v1/servers", registry),
        Route("/v1/servers/{name}/ensure", lifecycle("ensure_up"), methods=["POST"]),
        Route("/v1/servers/{name}/start", lifecycle("start"), methods=["POST"]),
        Route("/v1/servers/{name}/stop", lifecycle("stop"), methods=["POST"]),
        Route("/v1/gateway/servers", list_servers),
        Route("/v1/gateway/servers", add_server, methods=["POST"]),
        Route("/v1/gateway/servers/{name}", remove_server, methods=["DELETE"]),
        Route("/v1/gateway/servers/{name}/enable", enable_server, methods=["POST"]),
        Route("/v1/gateway/servers/{name}/disable", disable_server, methods=["POST"]),
        Route("/v1/gateway/servers/{name}/refresh", refresh_server, methods=["POST"]),
        Route("/v1/gateway/hubs", hubs),
        Route("/v1/gateway/groups", list_groups),
        Route("/v1/gateway/groups/{name}", set_group, methods=["PUT"]),
        Route("/v1/gateway/groups/{name}", remove_group, methods=["DELETE"]),
        Route("/v1/gateway/groups/{name}/policy", group_policy),
        Route("/v1/gateway/tools", list_tools),
        Route("/v1/gateway/tools/{name}/enable", enable_tool, methods=["POST"]),
        Route("/v1/gateway/tools/{name}/disable", disable_tool, methods=["POST"]),
        Route("/v1/config", read_config),
        Route("/v1/config/validate", validate),
        Route("/v1/config/diff", diff),
        Route("/v1/config/apply", apply, methods=["POST"]),
        Route("/v1/tokens/agent", agent_token),
        Route("/v1/catalogue/marketplaces", list_marketplaces),
        Route("/v1/catalogue/marketplaces", add_marketplace, methods=["POST"]),
        Route("/v1/catalogue/marketplaces/{name}", remove_marketplace, methods=["DELETE"]),
        Route("/v1/catalogue/sync", catalogue_sync, methods=["POST"]),
        Route("/v1/catalogue/records/{id:path}", read_record),
        Route("/v1/embeddings", embeddings, methods=["POST"]),
        Route("/v1/embeddings/pending", embeddings_pending),
        Route("/v1/embeddings/run", embeddings_run, methods=["POST"]),
        Route("/v1/search", search, methods=["POST"]),
        Route("/v1/skills/mcp", skills_mcp, methods=["POST"]),
        Route("/v1/storage/stage", stage, methods=["POST"]),
        Route("/v1/storage/buckets", list_buckets),
        Route("/v1/jobs", list_jobs),
        Route("/v1/jobs/{name}/runs", job_runs),
        Route("/v1/jobs/{name}/run", run_job, methods=["POST"]),
        Route("/v1/backup", list_backups),
        Route("/v1/backup", run_backup, methods=["POST"]),
        Route("/v1/backup/config", backup_config),
        Route("/v1/backup/plan", backup_plan),
        Route("/v1/memory/stats", memory_stats),
        Route("/v1/memory/namespaces", memory_namespaces),
        Route("/v1/memory/namespaces/{name}/memories", memory_list),
        Route("/v1/memory/export", memory_export),
        Route("/v1/context", context_list),
        Route("/v1/context/push", context_push, methods=["POST"]),
        Route("/v1/context/{kind}/{name}", context_read),
        Route("/v1/context/{kind}/{name}", context_write, methods=["PUT"]),
        Route("/v1/context/{kind}/{name}", context_delete, methods=["DELETE"]),
    ], exception_handlers={ControlError: control_error, BackupError: backup_error, ContextError: context_error, httpx.HTTPError: gateway_error,
                           Exception: unexpected},
       middleware=[Middleware(RequireToken, token=token,
                              policy_token=os.environ.get("CANOPY_POLICY_TOKEN", ""),
                              lifecycle_token=os.environ.get("CANOPY_LIFECYCLE_TOKEN", ""))], lifespan=lifespan)


DOCKER_CONTROL_URL = os.environ.get("CANOPY_DOCKER_CONTROL_URL", "http://docker-control:2375")
REAP_EVERY = float(os.environ.get("CANOPY_REAP_EVERY_SEC", "60"))


def docker_control_post(path: str) -> None:
    """Start or stop, through the proxy that allows only those (component `lifecycle`). 304: already so."""
    r = httpx.post(DOCKER_CONTROL_URL + path, timeout=30)
    if r.status_code not in (204, 304):
        raise LifecycleError(502, f"Docker refused {path}: {r.status_code} {r.text[:200]}")


def reaper(manager: Manager) -> None:
    """Stop idle on_demand servers. Quiet when the proxies are off: nothing is owned then."""
    while True:
        time.sleep(REAP_EVERY)
        try:
            for name in manager.reap():
                print(f"lifecycle: stopped {name} (idle)", flush=True)
        except httpx.ConnectError:
            pass
        except Exception as e:  # noqa: BLE001 - the reaper must keep running
            print(f"lifecycle: reap failed: {e!r}", flush=True)


def model_lookup(db: store.Db):
    def provider_model(model: str, provider: str) -> str:
        row = db.execute("SELECT provider_model FROM system.model_map WHERE model = %s AND provider = %s",
                         (model, provider)).fetchone()
        return row["provider_model"] if row else model
    return provider_model


def memory_store(db: store.Db, embedder: Embedder) -> mem.Memories:
    """The operators' view of memory: the whole store, embedding in this process rather than over HTTP."""
    model = os.environ.get("EMBED_MODEL", "bge-m3")

    def embed(texts: list[str]) -> list:
        data = embedder.embed(model, texts)["data"]
        return [d["embedding"] for d in sorted(data, key=lambda d: d.get("index", 0))]
    return mem.Memories(db, embed, model)


def main() -> None:
    store.migrate()
    db, control, storage = store.Db(), Control(), Storage()
    backups = Backups(db)
    storage.prepare()
    control.extra_checks["storage"] = storage.check
    resources = Resources()
    control.resources = resources.report
    control.registry = Registry(lambda: control.effective_config()["servers"], resources.docker_get,
                                resources.project).report
    control.manager = Manager(lambda: control.effective_config()["servers"], resources.docker_get,
                              docker_control_post, resources.project, expand=control.expanded)
    threading.Thread(target=reaper, args=(control.manager,), daemon=True).start()
    jobs = sched.CatalogueJobs(db, control._tool_text)
    context = UserContext(on_change=lambda: jobs.reindex_user_context())
    try:
        print(f"context: {context.prepare()} at {context.root}", flush=True)
    except Exception as e:  # noqa: BLE001 - a bad remote must not stop the API
        print(f"context: not ready: {e}", flush=True)
    embedder = Embedder(provider_model=model_lookup(db))
    memory = memory_store(db, embedder) if mem.enabled() else None
    memory_jobs = {"memory-embed": memory.embed_pending,
                   "memory-export": lambda: memory.export(mem.EXPORT_DIR)} if memory else {}
    scheduler = sched.Scheduler(db, {"sync": jobs.sync, "sync-recent": jobs.sync_recent,
                                     "gateway-refresh": jobs.gateway_refresh, "embed": jobs.embed, "health": control.health_job,
                                     "tool-refresh": control.refresh_job,
                                     **backups.actions(), **storage.actions(), **context.actions(),
                                     **memory_jobs})
    control.extra_checks["jobs"] = scheduler.check
    # The jobs need the seed's tokens: wait for its first apply rather than a fixed delay alone.
    threading.Thread(target=scheduler.loop, args=(lambda: control.last_apply is not None,), daemon=True).start()
    app = create_app(control, load_token(), embedder, scheduler, storage, backups, context, memory)
    uvicorn.run(app, host=os.environ.get("CANOPY_API_HOST", "0.0.0.0"), port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
