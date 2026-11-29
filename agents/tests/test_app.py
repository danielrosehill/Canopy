"""The runtime loads agents from a folder, skips broken ones, mounts hooks and keeps every route behind the key."""
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

KEY = "test-key"

GOOD = """
from agno.agent import Agent
from fastapi import APIRouter
from .helper import WORD

def build(ctx):
    return Agent(name="good", model=ctx.model(), telemetry=False)

def router(ctx, agent):
    r = APIRouter()
    @r.get("/ping")
    def ping():
        return {"word": WORD, "agent": agent.id, "state": ctx.data_dir.is_dir()}
    return r
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))


@pytest.fixture
def client(tmp_path, monkeypatch):
    agents = tmp_path / "agents"
    write(agents / "good" / "agent.py", GOOD)
    write(agents / "good" / "helper.py", "WORD = 'pong'\n")
    # an agent's repo mounted whole: code in agent/
    write(agents / "nested" / "agent" / "agent.py", GOOD.replace('"good"', '"nested"'))
    write(agents / "nested" / "agent" / "helper.py", "WORD = 'nested'\n")
    write(agents / "broken" / "agent.py", "def build(ctx):\n    raise ValueError('boom')\n")
    (agents / "not-an-agent").mkdir()
    monkeypatch.setenv("AGENTS_DIR", str(agents))
    monkeypatch.setenv("AGENTS_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("AGENTS_DEFAULT_MODEL", "example/model")
    monkeypatch.setenv("AGENTS_MODEL_API_KEY", "unused")
    monkeypatch.setenv("OS_SECURITY_KEY", KEY)
    monkeypatch.delenv("AGENTS_DB_URL", raising=False)
    from canopy_agents.app import create_app
    with TestClient(create_app()) as c:
        yield c


def auth():
    return {"Authorization": f"Bearer {KEY}"}


def test_health_is_open(client):
    assert client.get("/health").status_code == 200


def test_every_other_route_needs_the_key(client):
    assert client.get("/hooks/good/ping").status_code == 401
    assert client.get("/v1/agents/status").status_code == 401
    assert client.get("/agents").status_code == 401


def test_agents_load_and_broken_one_is_reported(client):
    s = client.get("/v1/agents/status", headers=auth()).json()
    assert s["loaded"] == ["good", "nested"]
    assert [f["name"] for f in s["failed"]] == ["broken"]
    assert "boom" in s["failed"][0]["error"]


def test_hook_routes_mount_with_relative_imports(client):
    assert client.get("/hooks/good/ping", headers=auth()).json() == {"word": "pong", "agent": "good", "state": True}
    assert client.get("/hooks/nested/ping", headers=auth()).json()["word"] == "nested"


def test_agentos_lists_the_agents(client):
    r = client.get("/agents", headers=auth())
    assert r.status_code == 200
    assert {a["id"] for a in r.json()} >= {"good", "nested"}


def test_refuses_to_start_without_a_key(monkeypatch, tmp_path):
    monkeypatch.delenv("OS_SECURITY_KEY", raising=False)
    monkeypatch.delenv("AGENTS_ALLOW_NO_KEY", raising=False)
    monkeypatch.setenv("AGENTS_DATA", str(tmp_path))
    from canopy_agents.app import create_app
    with pytest.raises(SystemExit):
        create_app()


def test_settings_are_per_agent(tmp_path):
    from canopy_agents.context import AgentContext
    ctx = AgentContext(name="my-agent", root=tmp_path, data_dir=tmp_path,
                       environ={"MY_AGENT_MODEL": "a/b", "MY_AGENT_MODEL_API_KEY": "k", "OTHER_MODEL": "x"})
    assert ctx.setting("MODEL") == "a/b"
    assert ctx.model().id == "a/b"
    with pytest.raises(RuntimeError):
        ctx.canopy_tools()


def test_canopy_url_is_per_group(tmp_path):
    from canopy_agents.context import AgentContext
    ctx = AgentContext(name="my-agent", root=tmp_path, data_dir=tmp_path,
                       environ={"AGENTS_CANOPY_MCP_URL": "http://gateway:8080/v0/groups/{group}/mcp"})
    assert ctx.canopy_url() == "http://gateway:8080/v0/groups/agent_my_agent/mcp"
    ctx.environ["MY_AGENT_CANOPY_GROUP"] = "custom"
    assert ctx.canopy_url().endswith("/groups/custom/mcp")
