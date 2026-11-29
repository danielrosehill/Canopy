"""MCP server registry, step 1 (src/canopy/lifecycle.py, docs/mcp-lifecycle.md): runtime validation, and
ownership only with a registry entry plus both labels for this instance. Nothing is started or stopped."""
from canopy import lifecycle as lc
from canopy.control import RUNTIME_KEY, server_digest


def entry(name: str, **runtime) -> dict:
    return {"name": name, "transport": "streamable_http", "url": f"http://{name}:3000/mcp",
            **({"runtime": runtime} if runtime else {})}


def ctr(service: str, labels: dict | None = None, state: str = "running", name: str | None = None) -> dict:
    return {"Id": service, "Names": [f"/{name or service}"], "State": state,
            "Labels": {lc.SERVICE_LABEL: service, **(labels or {})}}


def owned_labels(server: str, instance: str = "home") -> dict:
    return {lc.INSTANCE_LABEL: instance, lc.SERVER_LABEL: server}


# --- validation -----------------------------------------------------------------------------

def test_no_runtime_is_fine_and_means_always():
    assert lc.runtime_problems(entry("w")) == []
    assert lc.runtime_of(entry("w")) is None


def test_a_good_runtime_passes():
    assert lc.runtime_problems(entry("w", kind="container", service="weather-mcp", lifecycle="on_demand",
                                     idle_minutes=10, start_timeout_sec=30)) == []


def test_bad_runtimes_are_named():
    cases = {
        "kind": entry("w", kind="vm"),
        "service": entry("w", kind="container"),
        "service ": entry("w", kind="remote", service="x"),
        "lifecycle": entry("w", kind="container", service="x", lifecycle="sometimes"),
        "on_demand": entry("w", kind="stdio", lifecycle="on_demand"),
        "idle_minutes": entry("w", kind="container", service="x", idle_minutes=0),
        "start_timeout_sec": entry("w", kind="container", service="x", start_timeout_sec=True),
        "unknown": entry("w", kind="container", service="x", restart="always"),
    }
    for word, server in cases.items():
        problems = lc.runtime_problems(server)
        assert problems and any(word.strip() in p for p in problems), (word, problems)
    assert lc.runtime_problems({"name": "w", "runtime": "on"}) == ["w: `runtime` must be an object"]


def test_runtime_never_reaches_the_gateway_digest():
    plain = entry("w")
    with_runtime = {**plain, RUNTIME_KEY: {"kind": "container", "service": "w", "lifecycle": "on_demand"}}
    assert server_digest(plain) == server_digest(with_runtime)


# --- ownership ------------------------------------------------------------------------------

def test_owned_needs_entry_and_both_labels():
    row = lc.ownership(entry("w", kind="container", service="weather-mcp"),
                       [ctr("weather-mcp", owned_labels("w"))], "home")
    assert row["owned"] is True and row["state"] == "running" and row["why_not"] is None


def test_refusals_say_why():
    e = entry("w", kind="container", service="weather-mcp")
    cases = [
        ([], "no container"),
        ([ctr("weather-mcp")], "lacks the labels"),
        ([ctr("weather-mcp", {lc.INSTANCE_LABEL: "home"})], "lacks the labels"),
        ([ctr("weather-mcp", owned_labels("w", instance="someone-else"))], "this instance is 'home'"),
        ([ctr("weather-mcp", owned_labels("other"))], "not 'w'"),
        ([ctr("weather-mcp", owned_labels("w")), ctr("weather-mcp", owned_labels("w"), name="b")], "one is expected"),
    ]
    for containers, why in cases:
        row = lc.ownership(e, containers, "home")
        assert row["owned"] is False and why in row["why_not"], (why, row)


def test_entries_without_a_container_runtime_are_never_owned():
    assert lc.ownership(entry("w"), [ctr("w", owned_labels("w"))], "home")["why_not"] == "no runtime block"
    row = lc.ownership(entry("w", kind="remote"), [ctr("w", owned_labels("w"))], "home")
    assert row["owned"] is False and "kind remote" in row["why_not"]


def test_labelled_containers_no_entry_names_are_reported():
    servers = [entry("w", kind="container", service="weather-mcp"), entry("r", kind="remote")]
    containers = [ctr("weather-mcp", owned_labels("w")),                 # fine
                  ctr("ghost-mcp", owned_labels("ghost")),               # no entry
                  ctr("remote-thing", owned_labels("r")),                # entry, but not kind container
                  ctr("theirs-mcp", owned_labels("x", instance="other"))]  # another instance: not ours to report
    strays = lc.labelled_strays(servers, containers, "home")
    assert [s["container"] for s in strays] == ["ghost-mcp", "remote-thing"]


def test_instance_defaults_to_the_project(monkeypatch):
    monkeypatch.delenv("CANOPY_INSTANCE", raising=False)
    assert lc.instance_id("stack") == "stack"
    monkeypatch.setenv("CANOPY_INSTANCE", "home")
    assert lc.instance_id("stack") == "home"


def test_registry_report_reads_every_project(monkeypatch):
    monkeypatch.delenv("CANOPY_INSTANCE", raising=False)
    servers = [entry("w", kind="container", service="weather-mcp", lifecycle="on_demand"),
               {"name": "bad", "runtime": {"kind": "container"}}]
    containers = [ctr("weather-mcp", {**owned_labels("w", instance="stack"),
                                      "com.docker.compose.project": "weather-stack"}, state="exited")]
    calls = []

    def get(path):
        calls.append(path)
        return containers
    out = lc.Registry(lambda: servers, get, lambda: "stack").report()
    assert calls == ["/containers/json?all=1"]        # stopped containers too, from any project
    assert out["instance"] == "stack"
    assert out["servers"][0]["owned"] is True and out["servers"][0]["state"] == "exited"
    assert any("runtime.service" in p for p in out["problems"])
    assert out["servers"][1]["owned"] is False and "invalid" in out["servers"][1]["why_not"]
    no_kind = lc.ownership({"name": "k", "runtime": {"service": "x"}}, containers, "stack")
    assert no_kind["owned"] is False and no_kind["kind"] is None


# --- step 2: the manager --------------------------------------------------------------------

import asyncio  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402

from canopy.front import Front  # noqa: E402
from canopy.hub import HubError  # noqa: E402


class FakeDocker:
    """Containers by service; start and stop flip State. `starts_after` polls before Running."""

    def __init__(self, *containers, starts_after: int = 0, health: str | None = None):
        self.c = {c["Id"]: c for c in containers}
        self.posts: list[str] = []
        self.starts_after, self.health, self.polls = starts_after, health, 0

    def get(self, path: str):
        if path == "/containers/json?all=1":
            return list(self.c.values())
        cid = path.split("/")[2]
        c = self.c[cid]
        running = c["State"] == "running"
        if running and self.starts_after:
            self.polls += 1
            running = self.polls > self.starts_after
        state = {"Running": running, "Status": c["State"]}
        if self.health:
            state["Health"] = {"Status": self.health}
        return {"State": state}

    def post(self, path: str):
        self.posts.append(path)
        cid, action = path.split("/")[2], path.split("/")[3].split("?")[0]
        self.c[cid]["State"] = "running" if action == "start" else "exited"


def manager(docker: FakeDocker, servers: list[dict], now: list[float] | None = None, reachable=lambda u: True):
    now = now or [1000.0]
    return lc.Manager(lambda: servers, docker.get, docker.post, lambda: "home", reachable=reachable,
                      clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))


ON_DEMAND = entry("w", kind="container", service="weather-mcp", lifecycle="on_demand", idle_minutes=15,
                  start_timeout_sec=5)


@pytest.fixture(autouse=True)
def _no_instance(monkeypatch):
    monkeypatch.delenv("CANOPY_INSTANCE", raising=False)


def test_ensure_up_starts_an_owned_stopped_server():
    d = FakeDocker(ctr("weather-mcp", owned_labels("w"), state="exited"))
    out = manager(d, [ON_DEMAND]).ensure_up("w")
    assert out["started"] is True and d.posts == ["/containers/weather-mcp/start"]


def test_ensure_up_leaves_a_running_server_alone():
    d = FakeDocker(ctr("weather-mcp", owned_labels("w")))
    out = manager(d, [ON_DEMAND]).ensure_up("w")
    assert out == {"name": "w", "managed": True, "started": False, "state": "running"} and d.posts == []


def test_ensure_up_never_touches_what_it_does_not_own():
    d = FakeDocker(ctr("weather-mcp", state="exited"))            # no labels
    out = manager(d, [ON_DEMAND]).ensure_up("w")
    assert out["managed"] is False and "labels" in out["why_not"] and d.posts == []
    assert manager(d, [ON_DEMAND]).ensure_up("nobody")["managed"] is False


def test_manual_is_reported_never_started():
    manual = entry("w", kind="container", service="weather-mcp", lifecycle="manual")
    d = FakeDocker(ctr("weather-mcp", owned_labels("w"), state="exited"))
    assert manager(d, [manual]).ensure_up("w")["started"] is False and d.posts == []


def test_start_and_stop_by_hand_refuse_what_is_not_owned():
    d = FakeDocker(ctr("weather-mcp", owned_labels("w", instance="other"), state="exited"))
    m = manager(d, [ON_DEMAND])
    for action in (m.start, m.stop):
        with pytest.raises(lc.LifecycleError) as e:
            action("w")
        assert e.value.status == 409
    assert d.posts == []


def test_start_waits_for_health_and_the_port():
    d = FakeDocker(ctr("weather-mcp", owned_labels("w"), state="exited"), starts_after=3)
    out = manager(d, [ON_DEMAND]).start("w")
    assert out["started"] and out["seconds"] >= 1.5


def test_a_start_that_never_gets_healthy_times_out():
    d = FakeDocker(ctr("weather-mcp", owned_labels("w"), state="exited"), health="starting")
    with pytest.raises(lc.LifecycleError) as e:
        manager(d, [ON_DEMAND]).ensure_up("w")
    assert e.value.status == 504 and "did not start within 5s" in str(e.value)


def test_reap_stops_only_idle_owned_on_demand_servers():
    always = entry("a", kind="container", service="always-mcp")
    other = entry("o", kind="container", service="other-mcp", lifecycle="on_demand")
    d = FakeDocker(ctr("weather-mcp", owned_labels("w")), ctr("always-mcp", owned_labels("a")),
                   ctr("other-mcp"))                                            # not owned
    now = [1000.0]
    m = manager(d, [ON_DEMAND, always, other], now)
    assert m.reap() == []                       # first sight starts the idle clock
    now[0] += 10 * 60
    m.ensure_up("w")                            # a call resets it
    now[0] += 14 * 60
    assert m.reap() == []
    now[0] += 2 * 60
    assert m.reap() == ["w"] and d.posts == ["/containers/weather-mcp/stop?t=10"]


# --- the narrow token and the front door ----------------------------------------------------------

def test_the_lifecycle_token_opens_only_ensure(monkeypatch):
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from canopy.api import RequireToken

    def ok(_):
        return JSONResponse({"ok": True})
    app = Starlette(routes=[Route("/v1/servers/{name}/ensure", ok, methods=["POST"]),
                            Route("/v1/servers/{name}/stop", ok, methods=["POST"]), Route("/v1/status", ok)],
                    middleware=[Middleware(RequireToken, token="admin", lifecycle_token="life")])
    c = TestClient(app)
    life = {"Authorization": "Bearer life"}
    assert c.post("/v1/servers/w/ensure", headers=life).status_code == 200
    assert c.post("/v1/servers/w/stop", headers=life).status_code == 401
    assert c.get("/v1/status", headers=life).status_code == 401
    assert c.post("/v1/servers/w/stop", headers={"Authorization": "Bearer admin"}).status_code == 200


def front_with(handler) -> tuple[Front, list[str]]:
    seen = []

    def wrapped(request):
        seen.append(request.url.path)
        return handler(request)
    f = Front.__new__(Front)
    f.api = httpx.AsyncClient(base_url="http://api", transport=httpx.MockTransport(wrapped),
                              headers={"Authorization": "Bearer life"})
    f.unmanaged = {}
    return f, seen


def test_front_asks_before_a_call_and_remembers_unmanaged_servers():
    f, seen = front_with(lambda r: httpx.Response(200, json={"name": "x", "managed": False}))
    asyncio.run(f._ensure_up("x"))
    asyncio.run(f._ensure_up("x"))
    assert seen == ["/v1/servers/x/ensure"]


def test_front_stops_a_call_whose_server_did_not_start():
    f, _ = front_with(lambda r: httpx.Response(504, json={"error": "w did not start within 5s"}))
    with pytest.raises(HubError, match="did not start"):
        asyncio.run(f._ensure_up("w"))


def test_front_goes_ahead_when_the_api_is_away():
    def down(request):
        raise httpx.ConnectError("refused")
    f, _ = front_with(down)
    asyncio.run(f._ensure_up("w"))   # no error: the call proceeds as before
