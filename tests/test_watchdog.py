"""`canopy watchdog`: leaked stdio children, orphan MCP containers, memory that only grows."""
import importlib.machinery
import importlib.util
import subprocess
from pathlib import Path

PATH = Path(__file__).parent.parent / "clients" / "canopy"
loader = importlib.machinery.SourceFileLoader("canopy_cli_watchdog", str(PATH))
spec = importlib.util.spec_from_loader("canopy_cli_watchdog", loader)
cli = importlib.util.module_from_spec(spec)
loader.exec_module(cli)

MIB = cli.MIB


def proc_dump(uptime: float, procs: list[tuple]) -> str:
    """What PROC_SCRIPT prints, for (pid, ppid, state, start_ticks, rss_kb, cmd)."""
    out = f"{uptime} 1.0\n"
    for pid, ppid, state, start, rss, cmd in procs:
        rest = [state, str(ppid)] + ["0"] * 17 + [str(start)]
        out += f"\x1e{pid}\x1f{pid} (some name) {' '.join(rest)}\n\x1f{cmd} \x1fVmRSS:\t{rss} kB\n"
    return out


def test_parse_procs_reads_age_rss_and_skips_kernel_threads():
    text = proc_dump(1000.0, [(1, 0, "S", 100, 5000, "/gateway start"), (7, 1, "S", 90000, 2048, "npm exec x")])
    text += "\x1e9\x1f9 (kthread) S 2 " + "0 " * 18 + "\n\x1f\x1f"
    procs = cli.parse_procs(text, ticks=100)
    assert [p.pid for p in procs] == [1, 7]
    assert procs[1].age == 100.0 and procs[1].rss == 2 * MIB and procs[1].ppid == 1


def servers():
    return [{"name": "mail", "transport": "stdio", "command": "npx", "args": ["-y", "mail-mcp@2.0.0"]},
            {"name": "files", "transport": "stdio", "command": "uvx", "args": ["files-mcp"],
             "session_mode": "stateful"},
            {"name": "web", "transport": "streamable_http", "url": "http://web-mcp:3000/mcp"}]


def test_leaked_children_finds_orphans_stuck_and_duplicates():
    up = 100_000.0
    procs = cli.parse_procs(proc_dump(up, [
        (1, 0, "S", 0, 60000, "/gateway start"),
        (10, 1, "S", int((up - 10) * 100), 50000, "npm exec mail-mcp@2.0.0"),        # fresh call: fine
        (11, 1, "S", int((up - 7200) * 100), 50000, "npm exec mail-mcp@2.0.0"),      # stuck
        (12, 1, "S", int((up - 9000) * 100), 90000, "uv tool uvx old-mcp@1.0"),      # orphan, with a child
        (13, 12, "S", int((up - 9000) * 100), 10000, "python -m old_mcp"),
        (14, 1, "S", int((up - 50) * 100), 40000, "uv tool uvx files-mcp"),          # stateful, kept
        (15, 1, "S", int((up - 5000) * 100), 40000, "uv tool uvx files-mcp"),        # its older copy
    ]))
    found = {f["pid"]: f for f in cli.leaked_children(procs, servers(), max_age=3600)}
    assert set(found) == {11, 12, 15}
    assert found[11]["kind"] == "stuck" and found[11]["server"] == "mail"
    assert found[12]["kind"] == "orphan" and found[12]["pids"] == [12, 13] and found[12]["processes"] == 2
    assert found[15]["kind"] == "duplicate"


def test_a_disabled_server_makes_its_children_orphans():
    procs = cli.parse_procs(proc_dump(100.0, [(1, 0, "S", 0, 1, "/gateway"), (5, 1, "S", 9000, 1, "npm exec mail-mcp@2.0.0")]))
    off = [dict(servers()[0], enabled=False)]
    assert [f["kind"] for f in cli.leaked_children(procs, off, 3600)] == ["orphan"]


def test_memory_growing_and_near_limit():
    cfg = {"min_span": 6 * 3600, "growth_mib": 200, "growth_pct": 50}
    hist = {}
    for i in range(8):   # a leak: 300 MiB to 1 GiB over 7 hours
        hist = cli.record_memory(hist, [("a", "leaky", (300 + 100 * i) * MIB, 0),
                                        ("b", "steady", 500 * MIB, 0),
                                        ("c", "capped", 950 * MIB, 1000 * MIB)], now=i * 3600, keep=2 * 86400)
    kinds = {(f["kind"], f["container"]) for f in cli.memory_findings(hist, host_total=32 << 30, cfg=cfg)}
    assert kinds == {("growing", "leaky"), ("near-limit", "capped")}


def test_memory_history_drops_old_samples_and_gone_containers():
    hist = cli.record_memory({}, [("a", "x", 1, 0), ("b", "y", 1, 0)], now=0, keep=100)
    hist = cli.record_memory(hist, [("a", "x", 2, 0)], now=200, keep=100)
    assert list(hist) == ["a"] and hist["a"]["samples"] == [[200, 2]]


def container(name, image="", project="", aliases=(), ports=None, mode="bridge", labels=None, cid=None, cmd=None, health=None):
    return {"Id": cid or name, "Name": "/" + name,
            "Config": {"Image": image, "Hostname": cid or name, "Cmd": cmd, "Healthcheck": {"Test": health},
                       "Labels": {"com.docker.compose.project": project, **(labels or {})}},
            "HostConfig": {"NetworkMode": mode},
            "NetworkSettings": {"Networks": {"n": {"Aliases": list(aliases)}},
                                "Ports": {"3000/tcp": [{"HostIp": "0.0.0.0", "HostPort": str(p)}] for p in ports or []}}}


def test_orphan_containers():
    ups = servers() + [{"name": "lan", "transport": "streamable_http", "url": "http://192.168.1.5:8838/mcp"},
           {"name": "jabra", "transport": "streamable_http", "url": "http://192.168.1.5:8840/mcp"},
                       {"name": "off", "transport": "streamable_http", "url": "http://off-mcp:3000/mcp", "enabled": False}]
    cs = [container("web-mcp"),                                             # reached by name
          container("stale-mcp"),                                           # nobody
          container("off-mcp"),                                             # only a disabled upstream
          container("canopy-gateway-1", image="mcp/gw", project="canopy"),  # the stack's own
          container("quiet-mcp", labels={"canopy.watchdog.ignore": "true"}),
          container("jellyfin"),                                            # not an MCP server
          container("phone-mcp", mode="host", cmd=["--listen", "10.1.1.1:8838"]),   # host network, by port
          container("jabra-mcp", mode="host", health=["CMD", "curl", "http://10.1.1.1:8840/healthz"]),
          container("browser", cid="b1", aliases=["web-mcp-2"]),
          container("browser-mcp", mode="container:b1"),                    # shares a reached peer's network
          container("weather-mcp", labels={"canopy.server": "weather"}),   # on_demand: the gateway has the waker URL
          container("gone-mcp", labels={"canopy.server": "gone"})]         # labelled for no upstream
    ups.append({"name": "weather", "transport": "streamable_http", "url": "http://waker:8095/weather"})
    ups.append({"name": "b", "transport": "streamable_http", "url": "http://web-mcp-2:8931/mcp"})
    found = {f["container"] for f in cli.orphan_containers(cs, ups, "canopy")}
    assert found == {"stale-mcp", "off-mcp", "gone-mcp"}


def test_watchdog_on_and_off_keep_other_cron_lines(monkeypatch, tmp_path):
    tab = {"lines": ["15 3 * * * /usr/local/bin/backup.sh"]}

    def run(cmd, input=None, capture_output=False, text=False, check=False):
        if cmd == ["crontab", "-l"]:
            return subprocess.CompletedProcess(cmd, 0, "".join(f"{x}\n" for x in tab["lines"]), "")
        if cmd == ["crontab", "-"]:
            tab["lines"] = input.splitlines()
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(cmd)

    monkeypatch.setattr(cli.subprocess, "run", run)
    monkeypatch.setattr(cli, "places", lambda: cli.Place(tmp_path, tmp_path, tmp_path / "data", ""))
    cli.watchdog(["on", "15", "--fix"])
    cli.watchdog(["on", "15", "--fix"])
    mine = [x for x in tab["lines"] if cli.WATCHDOG_MARK in x]
    assert len(mine) == 1 and mine[0].startswith("*/15 * * * * ") and " watchdog --fix >> " in mine[0]
    cli.watchdog(["off"])
    assert tab["lines"] == ["15 3 * * * /usr/local/bin/backup.sh"]
