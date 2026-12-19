"""Tests for `probectl serve`: its JSON API against the CLI's `--json`, the request checks, the esp32-swd panel over
a fake `swdprobe`, and the page's files."""

from __future__ import annotations

import http.client
import importlib.util
import inspect
import json
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import probectl.web.scans
from conftest import SERIAL, Cli, World
from fake_swdprobe import ERRORS, USED_FIELDS, USED_METHODS, FakeProbe, FakeSwdProbe, MonitorState, TargetState, install
from probectl import Bench, Locks, PortResult, ScanReport, scan
from probectl.web import App, make_server
from probectl.web.server import Server, host_name, is_loopback

#: The hostname a reverse proxy forwards, as the tests' server allows it.
PROXY_HOST = "bench.example"


class Client:
    """Requests to a running server, as the page makes them unless told otherwise."""

    def __init__(self, port: int) -> None:
        self.port = port

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        host: str | None = None,
        header: bool = True,
        content_type: str = "application/json",
    ) -> tuple[int, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": host or f"127.0.0.1:{self.port}"}
        if header:
            headers["X-Probectl"] = "1"
        data = None
        if method == "POST":
            data = body if isinstance(body, bytes) else json.dumps(body if body is not None else {}).encode()
            headers["Content-Type"] = content_type
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        kind = response.getheader("Content-Type") or ""
        return response.status, json.loads(raw) if kind.startswith("application/json") else raw.decode()

    def get(self, path: str, **kw: Any) -> tuple[int, Any]:
        return self.request("GET", path, **kw)

    def post(self, path: str, body: Any = None, **kw: Any) -> tuple[int, Any]:
        return self.request("POST", path, body, **kw)


@pytest.fixture
def server(world: World) -> Iterator[Client]:
    """`probectl serve` on a free loopback port, in a thread, over the test's inventory and lock directory."""
    srv = make_server(App(allowed_hosts=[PROXY_HOST]), "127.0.0.1", 0)
    thread = threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield Client(srv.server_address[1])
    srv.shutdown()
    srv.server_close()


def test_bench_is_the_cli_json(server: Client, four_port: Bench, cli: Cli) -> None:
    """`GET /api/bench` holds what `probe list --all --json` and `status --json` print, held leases included."""
    four_port.add_board("spare", "nRF54L15")
    other = Locks()
    holder = {"pid": 5, "repo": "/src/acme", "purpose": "test"}
    other.acquire(["port/swd4.1"], holder)
    status, data = server.get("/api/bench")
    assert status == 200
    _, listing, _ = cli("probe", "list", "--all", "--json")
    _, held, _ = cli("status", "--json")
    other.release()
    assert {k: data[k] for k in json.loads(listing)} == json.loads(listing)
    assert data["leases"] == json.loads(held) == [{"lock": "port/swd4.1", "holder": holder}]
    assert [b["name"] for b in data["boards"]] == ["dk52-a", "dk54-a", "spare"]
    assert data["probes"][0]["port_status"][1]["held"] is True
    assert data["warnings"] == []


def test_probe_rs_listing_is_shared(server: Client, four_port: Bench, world: World) -> None:
    """Refreshes within the listing's lifetime run `probe-rs list` once between them."""
    before = world.calls().count("list")
    assert server.get("/api/bench")[0] == 200
    assert server.get("/api/bench")[0] == 200
    assert world.calls().count("list") == before + 1


def test_bench_warns_without_probe_rs(world: World, monkeypatch: pytest.MonkeyPatch, four_port: Bench) -> None:
    """With no probe-rs, the bench still loads, with presence unknown and a warning."""
    monkeypatch.setenv("PROBECTL_PROBE_RS", "/nonexistent/probe-rs")
    srv = make_server(App(), "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    try:
        status, data = Client(srv.server_address[1]).get("/api/bench")
    finally:
        srv.shutdown()
        srv.server_close()
    assert status == 200
    assert data["probes"][0]["present"] is None
    assert "probe-rs not found" in data["warnings"][0]


@pytest.mark.parametrize(
    "kw",
    [
        {"host": "evil.example"},
        {"host": "evil.example:7878"},
        {"header": False},
    ],
    ids=["other-host", "rebinding", "no-header"],
)
def test_refused_reads(server: Client, kw: dict[str, Any]) -> None:
    """An API read naming another host, or without the custom header, is refused."""
    status, data = server.get("/api/bench", **kw)
    assert status == 403
    assert "error" in data


def test_refused_form_post(server: Client) -> None:
    """A write that isn't JSON (what a cross-site form sends) is refused before it's routed."""
    status, data = server.post("/api/bench", b"a=1", content_type="application/x-www-form-urlencoded")
    assert status == 403
    assert "JSON body" in data["error"]


@pytest.mark.parametrize("host", [PROXY_HOST, "localhost", "[::1]:80"])
def test_allowed_hosts(server: Client, host: str) -> None:
    """Loopback names and the hosts given with `--allowed-host` pass the Host check."""
    assert server.get("/api/bench", host=host)[0] == 200


def test_unknown_route_and_method(server: Client) -> None:
    assert server.get("/api/nothing")[0] == 404
    status, data = server.post("/api/bench")
    assert status == 405
    assert "isn't allowed" in data["error"]


def test_page_is_served(server: Client) -> None:
    """The page and its files are served without the API's checks, and the page loads them."""
    status, page = server.get("/", header=False, host="anything.example")
    assert status == 200
    assert 'src="app.js"' in page and 'href="style.css"' in page
    assert server.get("/app.js", header=False)[0] == 200
    assert server.get("/style.css", header=False)[0] == 200
    assert server.get("/missing.js", header=False)[0] == 404


def test_host_name() -> None:
    assert host_name("127.0.0.1:7878") == "127.0.0.1"
    assert host_name("Bench.Example") == "bench.example"
    assert host_name("[::1]:7878") == "::1"
    assert host_name(None) is None


def test_is_loopback() -> None:
    assert is_loopback("127.0.0.1") and is_loopback("localhost") and is_loopback("::1")
    assert not is_loopback("0.0.0.0") and not is_loopback("192.0.2.1") and not is_loopback("bench.example")


def test_serve_command(cli: Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    """`probectl serve` prints its URL, warns when it isn't on loopback, and stops cleanly on Ctrl-C."""

    def interrupted(self: Server, *args: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(Server, "serve_forever", interrupted)
    code, out, err = cli("serve", "--port", "0")
    assert code == 0
    assert "Serving the bench at http://127.0.0.1:" in out
    assert "without authentication" not in err
    code, out, err = cli("serve", "--host", "0.0.0.0", "--port", "0", "--allowed-host", PROXY_HOST)
    assert code == 0
    assert "without authentication" in err


# Scans and intake

SEL2 = f"1209:0001-2:{SERIAL}"


def wait_scan(server: Client) -> dict[str, Any]:
    """Return the current scan once it has finished or failed."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status, data = server.get("/api/scans/current")
        assert status == 200
        if data["state"] != "running":
            return data
        time.sleep(0.02)
    raise AssertionError("the scan didn't finish")


def run_scan(server: Client, body: Any = None) -> dict[str, Any]:
    status, data = server.post("/api/scans", body or {})
    assert status == 200, data
    return wait_scan(server)


def by_port(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {p["port"]: p for p in data["ports"]}


def as_cli(report: dict[str, Any]) -> dict[str, Any]:
    """A scan report from the API without what the server adds for the intake forms."""
    ports = [{k: v for k, v in p.items() if k not in ("boards", "described")} for p in report["ports"]]
    return {**report, "ports": ports}


def identify_body(port: dict[str, Any], **answer: Any) -> dict[str, Any]:
    """The identify request the page sends for a port of the scan report."""
    read = port["read"]
    return {"port": port["port"], "device_id": read["device_id"], "dpidr": read["dpidr"], **answer}


@pytest.fixture
def unknown54(four_port: Bench, world: World) -> Bench:
    """`four_port` plus an nRF54L15 on port 2 that the inventory doesn't know."""
    world.target(SEL2, "nRF54L", [0x777, 0x1])
    return four_port


def test_scan_is_the_cli_json(server: Client, unknown54: Bench, cli: Cli) -> None:
    """A scan through the API reports what `scan --json` does, plus the intake forms' fields."""
    data = run_scan(server)
    assert data["state"] == "done" and data["error"] is None
    _, out, _ = cli("scan", "--json", "--no-input")
    assert as_cli(data["report"]) == json.loads(out)
    assert data["ports"] == data["report"]["ports"]
    port = by_port(data)["swd4.2"]
    assert port["outcome"] == "identify"
    assert port["described"] == ["nRF54L15", "device ID 0000077700000001"]
    assert port["boards"] == []


def test_scan_of_one_port(server: Client, unknown54: Bench) -> None:
    assert list(by_port(run_scan(server, {"only": ["swd4.1"]}))) == ["swd4.1"]
    status, data = server.post("/api/scans", {"only": ["nope.1"]})
    assert status == 400 and "no probe nope" in data["error"]
    assert server.post("/api/scans", {"only": "swd4"})[0] == 400


def test_no_scan_yet(server: Client) -> None:
    assert server.get("/api/scans/current") == (200, {"state": "none", "ports": [], "report": None})


@pytest.fixture
def stalled(monkeypatch: pytest.MonkeyPatch) -> Iterator[threading.Event]:
    """Makes the server's scans report swd4.0, then wait until the event is set."""
    go = threading.Event()

    def scan(bench: Bench, only: Any, *, progress: Any, **kw: Any) -> ScanReport:
        result = PortResult("swd4.0", "empty", "nothing answers")
        progress(result)
        go.wait(10)
        return ScanReport(ports=[result])

    monkeypatch.setattr(probectl.web.scans, "scan", scan)
    yield go
    go.set()


def test_one_scan_at_a_time(server: Client, four_port: Bench, stalled: threading.Event) -> None:
    """While a scan runs, its results so far are shown, and another scan or an identify is refused."""
    assert server.post("/api/scans", {})[0] == 200
    status, data = server.get("/api/scans/current")
    deadline = time.monotonic() + 5
    while not data["ports"] and time.monotonic() < deadline:
        status, data = server.get("/api/scans/current")
    assert data["state"] == "running" and [p["port"] for p in data["ports"]] == ["swd4.0"] and data["report"] is None
    status, data = server.post("/api/scans", {})
    assert status == 409 and "a scan is running" in data["error"]
    status, data = server.post("/api/identify", {"port": "swd4.0", "kind": "existing", "name": "dk52-a"})
    assert status == 409 and "a scan is running" in data["error"]
    stalled.set()
    assert wait_scan(server)["state"] == "done"
    assert server.post("/api/scans", {})[0] == 200


def test_failed_scan(server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    def scan(*args: Any, **kw: Any) -> ScanReport:
        raise RuntimeError("probe fell off")

    monkeypatch.setattr(probectl.web.scans, "scan", scan)
    data = run_scan(server)
    assert data["state"] == "failed" and data["error"] == "probe fell off"
    assert server.post("/api/scans", {})[0] == 200


def test_identify_new_board(server: Client, unknown54: Bench) -> None:
    """A new board is recorded as `scan -i` records it, and only its port's result changes."""
    before = run_scan(server)
    port = by_port(before)["swd4.2"]
    body = identify_body(port, kind="new", name="dk54-c", chip="nRF54L15", description="spare", tags="ci lab")
    status, data = server.post("/api/identify", body)
    assert status == 200, data
    assert data["port"]["outcome"] == "identified"
    assert data["port"]["message"].startswith("added new board dk54-c: nRF54L15")
    bench = Bench.open()
    board = bench.inventory.board("dk54-c")
    bench.close()
    assert (board.chip, board.device_id, board.description, board.tags) == (
        "nRF54L15",
        "0000077700000001",
        "spare",
        {"ci", "lab"},
    )
    assert board.placement is not None and board.placement.port_name == "swd4.2"
    after = wait_scan(server)
    assert by_port(after)["swd4.2"] == data["port"]
    assert {k: v for k, v in by_port(after).items() if k != "swd4.2"} == {
        k: v for k, v in by_port(before).items() if k != "swd4.2"
    }
    assert after["report"]["needs_attention"] == []
    status, data = server.post("/api/identify", {**body, "name": "dk54-d"})
    assert status == 409 and "left no swd4.2 to identify" in data["error"]


def test_identify_existing_board(server: Client, unknown54: Bench) -> None:
    """The existing boards offered are those the CLI offers, and picking one records the target's device ID."""
    unknown54.inventory.add_board("old54", "nRF54L15", spec="nrf54l15dk")
    offered: list[list[str]] = []
    scan(unknown54, ["swd4.2"], identify=lambda found, boards: offered.append([b.name for b in boards]))
    port = by_port(run_scan(server))["swd4.2"]
    assert [b["name"] for b in port["boards"]] == offered[0] == ["old54"]
    status, data = server.post("/api/identify", identify_body(port, kind="existing", name="old54"))
    assert status == 200, data
    assert data["port"]["outcome"] == "identified" and data["port"]["spec"] == "nrf54l15dk"
    bench = Bench.open()
    board = bench.inventory.board("old54")
    bench.close()
    assert board.device_id == "0000077700000001"
    assert board.placement is not None and board.placement.port_name == "swd4.2"


def test_identify_refuses_a_changed_target(server: Client, unknown54: Bench, world: World) -> None:
    """A target whose device ID changed since the scan is refused, and nothing is written."""
    port = by_port(run_scan(server))["swd4.2"]
    world.target(SEL2, "nRF54L", [0x999, 0x1])
    status, data = server.post("/api/identify", identify_body(port, kind="new", name="dk54-c", chip="nRF54L15"))
    assert status == 409
    assert data["error"] == "the target on swd4.2 changed since the scan: scan again"
    assert "dk54-c" not in {b.name for b in unknown54.boards()}
    assert by_port(wait_scan(server))["swd4.2"]["outcome"] == "identify"


def test_identify_held_port(server: Client, unknown54: Bench) -> None:
    port = by_port(run_scan(server))["swd4.2"]
    other = Locks()
    holder = {"pid": 7, "purpose": "flash"}
    other.acquire(["port/swd4.2"], holder)
    try:
        status, data = server.post("/api/identify", identify_body(port, kind="new", name="dk54-c", chip="nRF54L15"))
    finally:
        other.release()
    assert status == 409 and "pid 7" in data["error"] and data["holder"] == holder
    assert "dk54-c" not in {b.name for b in unknown54.boards()}


def test_identify_checks_the_answer(server: Client, unknown54: Bench, specs: Path, world: World) -> None:
    """A spec for another chip, a bad or taken name, and an unknown board are refused before anything is read."""
    port = by_port(run_scan(server))["swd4.2"]
    calls = len(world.calls())
    for answer, status, error in [
        ({"kind": "new", "name": "x", "chip": "nRF54L15", "spec": "dk52"}, 400, "is for a nRF52833_xxAA"),
        ({"kind": "new", "name": "bad name", "chip": "nRF54L15"}, 400, "invalid board name"),
        ({"kind": "new", "name": "dk52-a", "chip": "nRF54L15"}, 400, "already exists"),
        ({"kind": "new", "name": "x", "chip": ""}, 400, "needs a chip"),
        ({"kind": "existing", "name": "nope"}, 404, "no board nope"),
        ({"kind": "maybe", "name": "x"}, 400, "new or existing"),
    ]:
        got, data = server.post("/api/identify", identify_body(port, **answer))
        assert (got, error in data["error"]) == (status, True), data
    assert len(world.calls()) == calls
    status, data = server.post("/api/identify", identify_body(port, kind="new", name="x", chip="nRF54L15", spec="dk54"))
    assert (status, data.get("warnings")) == (200, []), data


@pytest.fixture
def specs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A specs directory in `$BOARDSPEC_DIR`: an nRF54L15 board, an nRF52833 board, and one naming no chip."""
    directory = tmp_path / "specs"
    directory.mkdir()
    for name, chip in [("dk54", "nRF54L15"), ("dk52", "nRF52833_xxAA")]:
        (directory / f"{name}.yaml").write_text(f"board:\n  description: {name} board\nprobe:\n  chip: {chip}\n")
    (directory / "anything.yaml").write_text("board:\n  description: anything\n")
    monkeypatch.setenv("BOARDSPEC_DIR", str(directory))
    return directory


def test_specs(server: Client, specs: Path) -> None:
    status, data = server.get("/api/specs?chip=nrf54l15")
    assert status == 200
    assert data["specs"] == [{"name": "dk54", "chip": "nRF54L15", "description": "dk54 board"}]
    assert data["dir"] == str(specs) and data["warning"] is None
    assert [s["name"] for s in server.get("/api/specs")[1]["specs"]] == ["anything", "dk52", "dk54"]


def test_specs_without_a_directory(server: Client) -> None:
    status, data = server.get("/api/specs?chip=nRF54L15")
    assert status == 200 and data["specs"] == [] and "BOARDSPEC_DIR" in data["warning"]


def test_chips(server: Client, world: World) -> None:
    status, data = server.get("/api/chips?prefix=stm32g03")
    assert status == 200
    assert data["chips"] and all(c.lower().startswith("stm32g03") for c in data["chips"])
    assert server.get("/api/chips?prefix=stm32g04")[0] == 200
    assert world.calls().count("chip list") == 1


def test_add_board(server: Client, four_port: Bench, specs: Path) -> None:
    """Adding a board places it on a free port, refuses a held one naming its holder, and returns the CLI's errors as
    400."""
    status, data = server.post(
        "/api/boards",
        {"name": "b1", "chip": "nRF54L15", "port": "swd4.2", "spec": "dk54", "tags": ["ci"], "dpidr": "0x2ba01477"},
    )
    assert status == 200, data
    assert data["board"]["placement"]["port_name"] == "swd4.2" and data["board"]["dpidr"] == 0x2BA01477
    assert data["board"]["tags"] == ["ci"] and data["warnings"] == []
    other = Locks()
    holder = {"pid": 7, "purpose": "flash"}
    other.acquire(["port/swd4.3"], holder)
    try:
        status, data = server.post("/api/boards", {"name": "b2", "chip": "nRF54L15", "port": "swd4.3"})
    finally:
        other.release()
    assert status == 409 and data["holder"] == holder
    assert "b2" not in {b.name for b in four_port.boards()}
    for body, error in [
        ({"name": "b1", "chip": "nRF54L15"}, "already exists"),
        ({"name": "b3", "chip": "nRF54L15", "spec": "dk52"}, "is for a nRF52833_xxAA"),
        ({"name": "b3", "chip": "nRF54L15", "port": "swd4"}, "has 4 ports"),
        ({"name": "b3", "chip": "nRF54L15", "dpidr": "x"}, "must be a number"),
        ({"name": "b3", "chip": "nRF54L15", "tags": ["no tag"]}, "invalid tag"),
        ({"name": "b 3", "chip": "nRF54L15"}, "invalid board name"),
    ]:
        status, data = server.post("/api/boards", body)
        assert (status, error in data["error"]) == (400, True), data
    status, data = server.post("/api/boards", {"name": "b3", "chip": "nRF54L15", "spec": "missing"})
    assert status == 200 and "no spec missing" in data["warnings"][0]


def test_add_probe(server: Client, four_port: Bench) -> None:
    status, data = server.post(
        "/api/probes", {"name": "swd2", "selector": "1209:0001:NEW1", "ports": 2, "manual": True, "tags": "lab"}
    )
    assert status == 200, data
    assert data["probe"] == {
        "name": "swd2",
        "selector": "1209:0001:NEW1",
        "ports": 2,
        "manual": True,
        "description": "",
        "tags": ["lab"],
    }
    for body, error in [
        ({"name": "swd2", "selector": "1209:0001:NEW2"}, "already exists"),
        ({"name": "swd3", "selector": "1209:0001:NEW1"}, "already has selector"),
        ({"name": "swd3", "selector": "1209:0001:NEW3", "ports": 0}, "at least one port"),
        ({"name": "swd3", "selector": "1209:0001:NEW3", "ports": "2"}, "must be a int"),
    ]:
        status, data = server.post("/api/probes", body)
        assert (status, error in data["error"]) == (400, True), data


# esp32-swd panels

PANEL = "/api/probes/swd4/esp32-swd"
POLLING = "/api/probes/swd4/esp32-swd/polling"


def four_interfaces(**kw: Any) -> FakeProbe:
    """An esp32-swd with an interface per port, an nRF52 on port 0 and nothing found on the others."""
    return FakeProbe(SERIAL, targets={0: (TargetState.PRESENT, 0x2BA01477), 3: (TargetState.UNKNOWN, None)}, **kw)


def test_panel(server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """The panel shows the probe's firmware, features, each port's target and polling, its routes and current."""
    install(monkeypatch, four_interfaces(polled=[True, True, False, True]))
    status, data = server.get(PANEL)
    assert status == 200, data
    assert (data["available"], data["found"], data["paused"], data["warning"], data["errors"]) == (
        True,
        True,
        None,
        None,
        [],
    )
    assert data["status"]["firmware_version"] == "0.4.0"
    assert data["status"]["features"]["current_monitor"] is True
    assert data["status"]["routes"] == [0, 1, 2, 3]
    assert [(p["port"], p["interface"], p["target"], p["dpidr"], p["polling"]) for p in data["ports"]] == [
        ("swd4.0", 0, "present", 0x2BA01477, True),
        ("swd4.1", 1, "absent", None, True),
        ("swd4.2", 2, "absent", None, False),
        ("swd4.3", 3, "unknown", None, True),
    ]
    assert data["current"] == {
        "state": "ok",
        "sample": 7,
        "age_ms": 120,
        "current_ma": 12.5,
        "bus_voltage_mv": 3300.0,
        "power_mw": pytest.approx(41.25),
    }


def test_panel_reads_status_at_most_every_few_seconds(
    server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Within the status's lifetime, a second request reads only the current."""
    probe = four_interfaces()
    install(monkeypatch, probe)
    server.get(PANEL)
    calls = len(probe.calls)
    assert server.get(PANEL)[0] == 200
    assert probe.calls[calls:] == [("current", None)]


def test_panel_routes_and_unrouted_ports(server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """On a probe whose interfaces have moved, ports no interface is on read as not routed, unasked, and the panel
    warns which leases reach another port."""
    probe = FakeProbe(SERIAL, routes=(3, 1), targets={3: (TargetState.PRESENT, 0x1)})
    install(monkeypatch, probe)
    data = server.get(PANEL)[1]
    assert [(p["interface"], p["target"]) for p in data["ports"]] == [
        (None, "not routed"),
        (1, "absent"),
        (None, "not routed"),
        (0, "present"),
    ]
    assert data["warning"] == "probectl reaches port N through interface N: leases of swd4.0 reach port 3"
    assert {port for name, port in probe.calls if name == "status"} <= {None, 1, 3}


def test_panel_ports_in_use(server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """A port whose interface another client holds reads as in use; with every interface held, so does the probe."""
    probe = four_interfaces(busy={2})
    install(monkeypatch, probe)
    assert [p["target"] for p in server.get(PANEL)[1]["ports"]] == ["present", "absent", "in use", "unknown"]
    probe.busy_all = True
    data = server.get("/api/probes/swd4/esp32-swd")[1]
    assert data["current"] == {"state": "in use"}


def test_panel_busy_probe(server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, four_interfaces(busy_all=True))
    data = server.get(PANEL)[1]
    assert data["found"] is True and data["status"] is None and data["note"].startswith("in use")


def test_panel_pauses_while_leased(server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """While probectl shows a port of the probe leased, the panel reads nothing and shows its last reading, paused
    with the holder; polling can't be switched."""
    fake = install(monkeypatch, four_interfaces())
    first = server.get(PANEL)[1]
    reads = fake.reads()
    other = Locks()
    holder = {"pid": 9, "repo": "/src/acme", "purpose": "test"}
    other.acquire(["port/swd4.2"], holder)
    try:
        status, data = server.get(PANEL)
        refused, error = server.post(POLLING, {"port": 0, "on": False})
    finally:
        other.release()
    assert fake.reads() == reads
    assert status == 200
    assert data["paused"] == {"port": "swd4.2", "holder": holder, "text": "paused while swd4.2 is leased by acme"}
    assert (data["ports"], data["current"]) == (first["ports"], first["current"])
    assert refused == 409 and error["holder"] == holder and "swd4.2 is leased" in error["error"]


def test_panel_never_reads_a_leased_probe(server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install(monkeypatch, four_interfaces())
    other = Locks()
    other.acquire(["port/swd4.0"], {"pid": 9})
    try:
        data = server.get(PANEL)[1]
    finally:
        other.release()
    assert fake.reads() == 0
    assert data["paused"]["text"] == "paused while swd4.0 is leased"


def test_panel_without_swdprobe(server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "swdprobe", None)
    status, data = server.get(PANEL)
    assert status == 200
    assert data["available"] is False and "probectl[esp32-swd]" in data["note"]
    assert server.post(POLLING, {"on": True})[0] == 400


def test_panel_probe_not_found(server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """A probe that isn't an esp32-swd on USB (another serial, or another VID:PID) says so, and unknown probes are
    404."""
    install(monkeypatch, FakeProbe("OTHER"))
    data = server.get(PANEL)[1]
    assert data["found"] is False and data["note"] == f"no esp32-swd with serial {SERIAL} is on USB"
    four_port.inventory.add_probe("jlink", "1366:0105:123", ports=1)
    data = server.get("/api/probes/jlink/esp32-swd")[1]
    assert data["found"] is False and "isn't 1209:0001" in data["note"]
    assert server.get("/api/probes/nope/esp32-swd")[0] == 404


def test_panel_errors(server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """Old firmware without polling, and a current monitor without a reading, show in the panel."""
    install(monkeypatch, four_interfaces(polling_supported=False, monitor=MonitorState.ABSENT))
    data = server.get(PANEL)[1]
    assert data["polling"] is None and "update the firmware" in data["errors"][0]
    assert data["current"] == {"state": "absent"}


def test_panel_without_a_monitor(server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """A build without a current monitor isn't asked for a reading."""
    probe = FakeProbe(SERIAL, current_ma=None)
    install(monkeypatch, probe)
    assert server.get(PANEL)[1]["current"] == {"state": "none"}
    assert ("current", None) not in probe.calls


def test_polling_switch(server: Client, four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """The switch calls `set_polling` with the port, or for every port, and the panel shows the result at once."""
    probe = four_interfaces()
    install(monkeypatch, probe)
    server.get(PANEL)
    status, data = server.post(POLLING, {"port": 2, "on": False})
    assert (status, data) == (200, {"polling": [True, True, False, True]})
    assert server.post(POLLING, {"on": False})[1] == {"polling": [False] * 4}
    assert [c for c in probe.calls if c[0] == "set_polling"] == [
        ("set_polling", (False, 2)),
        ("set_polling", (False, None)),
    ]
    assert [p["polling"] for p in server.get(PANEL)[1]["ports"]] == [False] * 4
    assert server.post(POLLING, {"port": 9, "on": True})[0] == 400
    assert server.post(POLLING, {"port": "2", "on": True})[0] == 400


@pytest.mark.skipif(importlib.util.find_spec("swdprobe") is None, reason="needs probectl[esp32-swd]")
def test_fake_swdprobe_matches_the_real_one() -> None:
    """The fake has the names, fields and parameters of the real library that the panel uses."""
    import swdprobe

    for name in [*ERRORS, "TargetState", "MonitorState", "list_probes"]:
        assert hasattr(swdprobe, name), name
    for cls, fields in USED_FIELDS.items():
        real = set(getattr(swdprobe, cls).__dataclass_fields__)
        assert set(fields) <= real, (cls, set(fields) - real)
    for method, params in USED_METHODS.items():
        assert list(inspect.signature(getattr(swdprobe.Probe, method)).parameters)[1:][: len(params)] == params
    assert {m.name for m in swdprobe.TargetState} == {m.name for m in TargetState}
    assert {m.name for m in swdprobe.MonitorState} == {m.name for m in MonitorState}
    assert issubclass(swdprobe.NotRouted, swdprobe.InvalidPort)
    assert isinstance(FakeSwdProbe([]), type(swdprobe))
