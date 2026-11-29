"""Resource use in /v1/status (src/canopy/resources.py): grouping by component, unclaimed services, other
projects ignored, the proxy being off, and that it never changes the health verdict."""
import json

import httpx

from canopy import resources as res
from canopy.control import Control

MB = 1024 * 1024


def container(cid: str, service: str, project: str = "stack") -> dict:
    return {"Id": cid, "Names": [f"/{project}-{service}-1"],
            "Labels": {res.PROJECT_LABEL: project, res.SERVICE_LABEL: service}}


def stats(mem_mb: int, cache_mb: int = 0, cpu: int = 0) -> dict:
    return {"memory_stats": {"usage": (mem_mb + cache_mb) * MB, "stats": {"inactive_file": cache_mb * MB}},
            "cpu_stats": {"cpu_usage": {"total_usage": 1000 + cpu}, "system_cpu_usage": 20000, "online_cpus": 4},
            "precpu_stats": {"cpu_usage": {"total_usage": 1000}, "system_cpu_usage": 10000}}


def fake_docker(containers: list[dict], by_id: dict[str, dict], me: dict | None = None):
    calls = []

    def get(path: str):
        calls.append(path)
        if path == "/containers/json":
            return containers
        if path == "/info":
            return {"MemTotal": 16000 * MB}
        if path.endswith("/stats?stream=false"):
            return by_id[path.split("/")[2]]
        if path.endswith("/json") and me is not None:
            return me
        raise AssertionError(path)
    return get, calls


def definitions():
    return {"api": "core", "db": "core", "voice": "voice"}, []


def test_groups_by_component_and_lists_unclaimed():
    get, _ = fake_docker(
        [container("a", "api"), container("b", "db"), container("c", "voice"), container("d", "my-sidecar"),
         container("e", "other-thing", project="someone-else")],
        {"a": stats(100, cache_mb=50, cpu=500), "b": stats(150), "c": stats(110), "d": stats(30)})
    out = res.Resources(get=get, project="stack", definitions=definitions).report()
    assert out["ok"] and out["enabled"] and out["project"] == "stack"
    assert out["components"] == {"core": {"mem_mb": 250, "services": {"api": 100, "db": 150}},
                                 "voice": {"mem_mb": 110, "services": {"voice": 110}}}
    assert out["unclaimed"] == {"my-sidecar": 30}          # an overlay service no component claims
    assert out["total"]["mem_mb"] == 390                   # the other project is not counted
    assert out["total"]["host_mem_mb"] == 16000
    assert out["total"]["cpu_pct"] == 20.0                 # 500/10000 of the system, times 4 cores


def test_replicas_of_one_service_add_up():
    get, _ = fake_docker([container("a", "voice"), container("b", "voice")], {"a": stats(40), "b": stats(60)})
    out = res.Resources(get=get, project="stack", definitions=definitions).report()
    assert out["components"]["voice"] == {"mem_mb": 100, "services": {"voice": 100}}


def test_project_comes_from_this_containers_own_labels(monkeypatch):
    monkeypatch.delenv("CANOPY_COMPOSE_PROJECT", raising=False)
    monkeypatch.setattr(res.socket, "gethostname", lambda: "abc123")
    get, calls = fake_docker([container("a", "api", project="renamed")], {"a": stats(10)},
                             me={"Config": {"Labels": {res.PROJECT_LABEL: "renamed"}}})
    out = res.Resources(get=get, definitions=definitions).report()
    assert out["project"] == "renamed" and out["components"]["core"]["mem_mb"] == 10
    assert "/containers/abc123/json" in calls


def test_cached_within_the_ttl():
    get, calls = fake_docker([container("a", "api")], {"a": stats(10)})
    now = [0.0]
    r = res.Resources(get=get, project="stack", definitions=definitions, ttl=30, clock=lambda: now[0])
    r.report()
    n = len(calls)
    now[0] = 10
    r.report()
    assert len(calls) == n
    now[0] = 31
    r.report()
    assert len(calls) > n


def test_no_proxy_means_off_not_broken():
    def get(path):
        raise httpx.ConnectError("name not known")
    out = res.Resources(get=get, project="stack", definitions=definitions).report()
    assert out["ok"] is True and out["enabled"] is False and "resources" in out["reason"]


def test_other_errors_are_reported():
    def get(path):
        raise httpx.HTTPStatusError("403", request=httpx.Request("GET", "http://x"), response=httpx.Response(403))
    out = res.Resources(get=get, project="stack", definitions=definitions).report()
    assert out["ok"] is False and "403" in out["error"]


def test_definitions_local_rules(tmp_path):
    shipped, local = tmp_path / "shipped", tmp_path / "local"
    for root, name, body in ((shipped, "core", {"services": ["api", "db"]}),
                             (local, "mine", {"tier": "local", "services": ["my-sidecar"]}),
                             (local, "core", {"tier": "local", "services": ["x"]}),          # reuses a shipped name
                             (local, "sneaky", {"tier": "built-in", "services": ["y"]})):   # not tier local
        (root / name).mkdir(parents=True)
        (root / name / "component.json").write_text(json.dumps({"name": name, **body}))
    (local / "broken").mkdir()
    (local / "broken" / "component.json").write_text("{")
    owner, problems = res.load_definitions(shipped, local)
    assert owner == {"api": "core", "db": "core", "my-sidecar": "mine"}
    assert len(problems) == 3


def test_shipped_definitions_claim_the_proxy():
    owner, problems = res.load_definitions(res.Path(__file__).parent.parent / "components", res.Path("/nonexistent"))
    assert owner["docker-proxy"] == "resources" and owner["api"] == "core" and not problems


def test_status_carries_resources_without_changing_ok(tmp_path):
    control = Control.__new__(Control)
    control.extra_checks = {}
    control.last_apply = None
    for name in ("_check_gateway", "_check_upstreams", "_check_groups", "_check_catalogue", "_check_toolbox"):
        setattr(control, name, lambda: {"ok": True})
    control.resources = lambda: {"ok": False, "enabled": True, "error": "boom"}
    out = control.status()
    assert out["ok"] is True and out["resources"]["error"] == "boom" and "resources" not in out["components"]
    control.resources = None
    assert "resources" not in control.status()
