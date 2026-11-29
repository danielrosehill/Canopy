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
