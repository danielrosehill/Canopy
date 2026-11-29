"""Components (docs/components.md): the shipped definitions match compose.yaml, and `canopy components` reads them."""
import importlib.machinery
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
loader = importlib.machinery.SourceFileLoader("canopy_cli_components", str(ROOT / "clients" / "canopy"))
spec = importlib.util.spec_from_loader("canopy_cli_components", loader)
cli = importlib.util.module_from_spec(spec)
loader.exec_module(cli)


def compose_services() -> dict[str, str | None]:
    """service -> its profile (None when always on), read from compose.yaml without a YAML parser."""
    out: dict[str, str | None] = {}
    service = None
    in_services = False
    for line in (ROOT / "compose.yaml").read_text().splitlines():
        if re.match(r"^\S", line):
            in_services = line.startswith("services:")
            service = None
            continue
        m = re.match(r"^  ([a-z0-9-]+):\s*$", line)
        if in_services and m:
            service = m.group(1)
            out[service] = None
        m = re.match(r"^    profiles: \[(.*)\]", line)
        if in_services and service and m:
            out[service] = m.group(1).strip()
    return out


def shipped() -> list[dict]:
    return [json.loads(f.read_text()) for f in sorted((ROOT / "components").glob("*/component.json"))]


def test_every_shipped_component_matches_compose():
    services = compose_services()
    claimed = set()
    for c in shipped():
        assert c["tier"] in ("built-in", "suggested"), c["name"]
        assert (ROOT / c["docs"]).is_file(), c["name"]
        for s in c["services"]:
            assert s in services, f"{c['name']}: no service {s} in compose.yaml"
            assert services[s] == c["profile"], f"{c['name']}: {s} has profile {services[s]}"
            assert s not in claimed, f"{s} claimed twice"
            claimed.add(s)
    profiled = {s for s, p in services.items() if p}
    assert profiled <= claimed, f"profiled services no component claims: {profiled - claimed}"


def test_shipped_components_carry_no_values():
    for f in (ROOT / "components").glob("*/component.json"):
        text = f.read_text()
        assert not re.search(r"https?://|\b\d{1,3}(\.\d{1,3}){3}\b|@", text), f


@pytest.fixture
def folders(tmp_path, monkeypatch):
    monkeypatch.setenv("CANOPY_AGENT_DATA", str(tmp_path / "agent"))
    monkeypatch.setenv("CANOPY_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("COMPOSE_PROFILES", raising=False)
    monkeypatch.delenv("CANOPY_OVERLAY", raising=False)
    monkeypatch.setattr(cli, "REPO", ROOT)
    (tmp_path / "agent").mkdir()
    return tmp_path / "agent"


def local_component(agent: Path, name: str, **extra) -> None:
    d = agent / "components" / name
    d.mkdir(parents=True)
    (d / "component.json").write_text(json.dumps({"name": name, "tier": "local", "profile": name,
                                                  "services": [name], "ram_estimate_mb": 40, **extra}))


def test_on_follows_compose_profiles_and_core_is_always_on(folders, monkeypatch):
    monkeypatch.setenv("COMPOSE_PROFILES", "voice")
    rows = {r["name"]: r for r in cli.component_rows()}
    assert rows["core"]["on"] and rows["voice"]["on"]
    assert not rows["ui"]["on"]


def test_missing_secrets_are_named(folders, monkeypatch):
    monkeypatch.delenv("TUNNEL_TOKEN", raising=False)
    (folders / "secrets.env").write_text("TS_AUTHKEY=x\n")
    rows = {r["name"]: r for r in cli.component_rows()}
    assert rows["tunnel"]["missing_secrets"] == ["TUNNEL_TOKEN"]
    assert rows["tailnet"]["missing_secrets"] == []


def test_local_components_are_listed(folders):
    local_component(folders, "my-stt")
    rows = {r["name"]: r for r in cli.component_rows()}
    assert rows["my-stt"]["tier"] == "local"


def test_local_component_may_not_claim_a_shipped_name_or_tier(folders):
    local_component(folders, "voice")
    with pytest.raises(SystemExit):
        cli.load_components()


def test_local_component_must_be_tier_local(folders):
    local_component(folders, "mine", tier="built-in")
    with pytest.raises(SystemExit):
        cli.load_components()
