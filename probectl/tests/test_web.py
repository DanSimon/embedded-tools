"""Tests for `probectl serve`: its JSON API against the CLI's `--json`, the request checks, and the page's files."""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from conftest import Cli, World
from probectl import Bench, Locks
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
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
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
    threading.Thread(target=srv.serve_forever, daemon=True).start()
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
    assert not is_loopback("0.0.0.0") and not is_loopback("172.21.0.1") and not is_loopback("bench.example")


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
