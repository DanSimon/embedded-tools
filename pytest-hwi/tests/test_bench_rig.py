"""Tests for bench rigs: `BenchRig` leases, default selection by `available()`, device-ID checks and the listing."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator

import pytest

from probectl import Bench as Inventory
from probectl import Locks

from .conftest import Bench, World

SERIAL = "SER1"
#: Selector of each port on the fake 4-port probe.
PORT = [f"1209:0001-{n}:{SERIAL}" for n in range(4)]
DK54_A = [0x54A, 0x1]
DK54_B = [0x54B, 0x1]
HOLDER = {"pid": 4242, "host": "bench", "repo": "/src/esp32-swd"}

#: Rigs for a pytester suite: a board tagged nrf54l15_dk, a whole probe tagged esp32_swd_dut, and a non-bench rig.
RIGS = """
from pytest_hwi.bench import BenchRig
from probectl import Locks


class Board(BenchRig):
    def detect(self):
        log("detect", self.name, self.selector)
        return True

    def open(self):
        return self


nrf = Board("nrf54l15", tags={"nrf54l15_dk"}, description="nRF54L15 DK")
dut = Board("dut", probe_tags={"esp32_swd_dut"})
board = rig_fixture(nrf)
probe = rig_fixture(dut)
plain = rig_fixture(FileRig("plain"))
"""

TESTS = """
from probectl import Locks

def test_board(board):
    assert board.board.name == "dk54-a"
    assert board.port == "swd4.1"
    assert board.selector == "1209:0001-1:SER1"
    assert board.boards == {1: board.board}
    held = dict(Locks().status())
    assert "project" not in held["port/swd4.1"] and held["port/swd4.1"]["repo"]
    assert "rig/nrf54l15" in held

def test_plain(plain):
    pass
"""


@pytest.fixture
def inventory() -> Iterator[Inventory]:
    """The machine's inventory: a 4-port probe tagged esp32_swd_dut with dk54-a (spec nrf54l15dk, tagged
    nrf54l15_dk) on port 1."""
    bench = Inventory.open()
    bench.inventory.add_probe("swd4", f"1209:0001:{SERIAL}", ports=4, tags={"esp32_swd_dut"})
    bench.add_board(
        "dk54-a",
        "nRF54L15",
        device_id="0000054a00000001",
        at=("swd4", 1),
        spec="nrf54l15dk",
        tags={"nrf54l15_dk"},
    )
    bench.add_board("dk54-b", "nRF54L15", device_id="0000054b00000001")
    yield bench
    bench.close()


@pytest.fixture
def suite(bench: Bench, world: World, inventory: Inventory) -> Bench:
    """A suite with the bench rigs, the probe on USB and dk54-a on its port."""
    world.probe(SERIAL, [0, 1, 2, 3])
    world.target(PORT[1], "nRF54L", DK54_A)
    bench.conftest(RIGS)
    bench.pytester.makepyfile(TESTS)
    bench.connect("plain")
    return bench


def test_tag_rig_gets_its_board(suite: Bench) -> None:
    suite.pytester.runpytest("-k", "board or plain").assert_outcomes(passed=2, deselected=0)
    assert "detect nrf54l15 1209:0001-1:SER1" in suite.events()
    assert Locks().status() == []


def test_probe_rig_gets_the_probe_and_its_boards(suite: Bench) -> None:
    suite.pytester.makepyfile(
        test_probe="""
        def test_probe(probe):
            assert probe.board is None and probe.port is None
            assert probe.selector == "1209:0001:SER1"
            assert {n: b.name for n, b in probe.boards.items()} == {1: "dk54-a"}
        """
    )
    suite.pytester.runpytest("test_probe.py").assert_outcomes(passed=1)


def test_missing_hardware_is_deselected_by_default(bench: Bench, world: World, inventory: Inventory) -> None:
    world.probe(SERIAL, [0, 1, 2, 3])
    world.target(PORT[1], "nRF54L", DK54_A)
    inventory.unplace("dk54-a")
    bench.conftest(RIGS)
    bench.pytester.makepyfile(TESTS)
    bench.connect("plain")
    result = bench.pytester.runpytest()
    result.assert_outcomes(passed=1, deselected=1)
    result.stdout.fnmatch_lines(["pytest-hwi: not on this machine, so deselected: nrf54l15"])


def test_unplugged_probe_deselects_its_rigs(bench: Bench, inventory: Inventory) -> None:
    bench.conftest(RIGS)
    bench.pytester.makepyfile(TESTS + "\ndef test_probe(probe):\n    pass\n")
    bench.connect("plain")
    result = bench.pytester.runpytest()
    result.assert_outcomes(passed=1, deselected=2)
    result.stdout.fnmatch_lines(["pytest-hwi: not on this machine, so deselected: dut, nrf54l15"])


def test_missing_probe_rs_says_so(bench: Bench, inventory: Inventory, monkeypatch: pytest.MonkeyPatch) -> None:
    """With an inventory but no probe-rs, bench rigs are deselected with the reason, not "not on this machine"."""
    monkeypatch.setenv("PROBECTL_PROBE_RS", "/nonexistent/probe-rs")
    bench.conftest(RIGS)
    bench.pytester.makepyfile(TESTS + "\ndef test_probe(probe):\n    pass\n")
    bench.connect("plain")
    result = bench.pytester.runpytest()
    result.assert_outcomes(passed=1, deselected=2)
    result.stdout.fnmatch_lines(
        ["pytest-hwi: can't find the bench hardware, so deselected: dut, nrf54l15 (probe-rs not found *)"]
    )
    result = bench.pytester.runpytest("--hwi-rigs", "?")
    result.stdout.fnmatch_lines(
        ["             can't look for it (board tagged nrf54l15_dk: dk54-a on swd4.1; probe-rs not found *)"]
    )
    result = bench.pytester.runpytest("--hwi-rigs", "nrf54l15,plain")
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*RigUnavailable: rig nrf54l15's hardware wasn't leased: probe-rs not found*"])


def test_no_inventory_and_no_probe_rs_stays_quiet(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """CI without probe-rs: the usual "not on this machine" line, no probe-rs complaint."""
    monkeypatch.setenv("PROBECTL_PROBE_RS", "/nonexistent/probe-rs")
    bench.conftest(RIGS)
    bench.pytester.makepyfile(TESTS)
    bench.connect("plain")
    result = bench.pytester.runpytest()
    result.assert_outcomes(passed=1, deselected=1)
    assert "probe-rs" not in result.stdout.str()


def test_no_inventory_deselects_and_creates_nothing(bench: Bench) -> None:
    """CI: no inventory and no probes, so bench rigs are left out and nothing is written."""
    bench.conftest(RIGS)
    bench.pytester.makepyfile(TESTS)
    bench.connect("plain")
    result = bench.pytester.runpytest()
    result.assert_outcomes(passed=1, deselected=1)
    assert not os.path.exists(os.environ["PROBECTL_DB"])


def test_explicit_selection_of_missing_rig_errors(bench: Bench, inventory: Inventory) -> None:
    bench.conftest(RIGS)
    bench.pytester.makepyfile(TESTS)
    bench.connect("plain")
    result = bench.pytester.runpytest("--hwi-rigs", "nrf54l15,plain")
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*RigUnavailable: rig nrf54l15's hardware wasn't leased: it isn't on this machine*"])
    assert "every rig is selected" not in result.stdout.str()


def test_busy_board_stops_the_run(suite: Bench) -> None:
    with Locks() as other:
        other.acquire(["port/swd4.1"], HOLDER)
        result = suite.pytester.runpytest()
    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(
        [
            "*no free board tagged nrf54l15_dk: port/swd4.1 is in use by pid 4242 on bench, repo /src/esp32-swd*--hwi-wait*"
        ]
    )
    assert suite.events() == []


def test_wait_for_busy_board(suite: Bench) -> None:
    other = Locks()
    other.acquire(["port/swd4.1"], HOLDER)
    threading.Timer(1.0, other.release).start()
    result = suite.pytester.runpytest("--hwi-wait")
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(
        ["*waiting for a free board tagged nrf54l15_dk (port swd4.1 in use by pid 4242 on bench, repo /src/esp32-swd*"]
    )


def test_probe_rig_and_board_rig_share_a_lock(suite: Bench) -> None:
    """A whole-probe lease covers the board rig's board, so the second suite waits."""
    with Locks() as other:
        other.acquire([f"port/swd4.{n}" for n in range(4)], HOLDER)
        result = suite.pytester.runpytest("-k", "board")
    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(["*port/swd4.1 is in use by pid 4242*"])


def test_wrong_board_fails_every_test_after_one_check(suite: Bench, world: World) -> None:
    world.target(PORT[1], "nRF54L", DK54_B)
    suite.pytester.makepyfile(test_more="def test_again(board):\n    pass\n")
    result = suite.pytester.runpytest()
    result.assert_outcomes(passed=1, errors=2)
    result.stdout.fnmatch_lines(["*WrongBoard: swd4.1 has dk54-b, not dk54-a; run `probectl scan`*"])
    result.stdout.fnmatch_lines(["*rig nrf54l15 failed its check earlier in this session: swd4.1 has dk54-b*"])
    reads = [c for c in world_calls() if c.startswith(("read", "dap"))]
    assert reads == [f"dap {PORT[1]}"]  # read directly, once


def test_unknown_board(suite: Bench, world: World) -> None:
    world.target(PORT[1], "nRF54L", [0x777, 0x1])
    result = suite.pytester.runpytest()
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*swd4.1 has an unknown board (device ID 0000077700000001), not dk54-a*"])


def test_unreadable_device_id_warns(suite: Bench, world: World) -> None:
    world.target(PORT[1], "nRF54L", None)
    result = suite.pytester.runpytest("-k", "board")
    result.assert_outcomes(passed=1, deselected=1, warnings=1)
    result.stdout.fnmatch_lines(["*BenchWarning: rig nrf54l15: couldn't read the device ID on swd4.1*"])


def test_rp2040_board_isnt_verified(suite: Bench, world: World, inventory: Inventory) -> None:
    """An RP2040 board's recorded flash ID isn't read at the session's start (that would reboot it), and there's no
    warning about it."""
    inventory.unplace("dk54-a")
    inventory.add_board("pico-a", "RP2040", device_id="5003151908968f1c", at=("swd4", 1), tags={"nrf54l15_dk"})
    world.target(PORT[1], "RP2040", [0x50031519, 0x08968F1C])
    suite.pytester.makepyfile(test_pico="def test_pico(board):\n    assert board.board.name == 'pico-a'\n")
    result = suite.pytester.runpytest("test_pico.py")
    result.assert_outcomes(passed=1)
    assert "BenchWarning" not in result.stdout.str()
    assert not [c for c in world_calls() if c.startswith(("read", "dap", "rp2040"))]


def test_no_hint_for_bench_rigs(suite: Bench) -> None:
    """A bench rig that's on the bench but not detected gets no HWI_RIGS hint: its availability is known."""
    suite.conftest(RIGS + "\nBoard.detect = lambda self: False\nnrf.settle_s = 0.1\n")
    result = suite.pytester.runpytest("-k", "board")
    result.assert_outcomes(errors=1, deselected=1)
    assert "every rig is selected" not in result.stdout.str()


def test_check_bench_rigs(suite: Bench, world: World) -> None:
    result = suite.pytester.runpytest("--hwi-check")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(
        [
            "  nrf54l15   ready (dk54-a on swd4.1 (nrf54l15dk), device ID checked)",
            "  plain      ready",
            "  dut        not checked: no selected test uses it",
        ]
    )
    assert Locks().status() == []

    world.target(PORT[1], "nRF54L", None)
    result = suite.pytester.runpytest("--hwi-check")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(
        ["  nrf54l15   ready (dk54-a on swd4.1 (nrf54l15dk), device ID not checked (couldn't read it))"]
    )

    world.target(PORT[1], "nRF54L", DK54_B)
    result = suite.pytester.runpytest("--hwi-check")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(
        ["  nrf54l15   failed its check (WrongBoard: swd4.1 has dk54-b, not dk54-a; run `probectl scan`)"]
    )


def test_check_probe_rig(suite: Bench) -> None:
    suite.pytester.makepyfile(test_probe="def test_probe(probe):\n    pass\n")
    result = suite.pytester.runpytest("--hwi-check", "test_probe.py")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(["  dut        ready (swd4)"])


def test_check_busy_board(suite: Bench) -> None:
    with Locks() as other:
        other.acquire(["port/swd4.1"], HOLDER)
        result = suite.pytester.runpytest("--hwi-check")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    result.stdout.fnmatch_lines(
        [
            "  nrf54l15   busy: port swd4.1 held by pid 4242 on bench (esp32-swd)",
            "  plain      ready",
        ]
    )
    assert not [e for e in suite.events() if "nrf54l15" in e]


def test_listing_shows_where(suite: Bench, inventory: Inventory) -> None:
    inventory.place("dk54-b", "swd4", 2)
    inventory.inventory.set_board("dk54-b", add_tags={"nrf54l15_dk"})
    result = suite.pytester.runpytest("--hwi-rigs", "?")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(
        [
            "Rigs this suite knows (*):",
            "",
            "  dut                      0 tests   selected",
            "             probe tagged esp32_swd_dut: swd4 (swd4.1 dk54-a, swd4.2 dk54-b), free",
            "  nrf54l15   nRF54L15 DK    1 test   selected",
            "             board tagged nrf54l15_dk: dk54-a on swd4.1, free; dk54-b on swd4.2, free",
            "  plain                     1 test   selected",
            "             can't tell from here: --hwi-check runs its detect",
        ]
    )


def test_listing_shows_holders(suite: Bench, inventory: Inventory) -> None:
    inventory.place("dk54-b", "swd4", 2)
    inventory.inventory.set_board("dk54-b", add_tags={"nrf54l15_dk"})
    with Locks() as other:
        other.acquire(["port/swd4.2"], {**HOLDER, "purpose": "pytest-hwi rigs dut"})
        result = suite.pytester.runpytest("--hwi-rigs", "?")
        assert [n for n, _ in Locks().status()] == ["port/swd4.2"]
    result.stdout.fnmatch_lines(
        [
            "  dut  *",
            "             probe tagged esp32_swd_dut: swd4 (*), swd4.2 held by pid 4242 on bench (esp32-swd, pytest-hwi rigs dut)",
            "  nrf54l15  *",
            "             board tagged nrf54l15_dk: dk54-a on swd4.1, free; dk54-b on swd4.2, held by pid 4242 on bench (*)",
        ]
    )


def test_listing_without_the_hardware(bench: Bench) -> None:
    bench.conftest(RIGS)
    bench.pytester.makepyfile(TESTS)
    result = bench.pytester.runpytest("--hwi-rigs", "?")
    result.stdout.fnmatch_lines(
        [
            "  dut                      0 tests   not on this machine",
            "             not on this machine (no probe tagged esp32_swd_dut that isn't manual)",
            "  nrf54l15   nRF54L15 DK    1 test   not on this machine",
            "             not on this machine (no board tagged nrf54l15_dk is placed on a non-manual probe)",
        ]
    )


def test_bench_rig_arguments() -> None:
    from pytest_hwi.bench import BenchRig

    class R(BenchRig[None]):
        def detect(self) -> bool:
            return True

        def open(self) -> None:
            return None

    with pytest.raises(ValueError, match="needs needs, tags or probe_tags"):
        R("x")
    with pytest.raises(ValueError, match="probe_tags alone"):
        R("x", tags={"a"}, probe_tags={"b"})
    with pytest.raises(ValueError, match="probe_tags alone"):
        R("x", needs="chip.model=nrf54l15", probe_tags={"b"})
    with pytest.raises(RuntimeError, match="holds no lease"):
        _ = R("x", tags={"a"}).selector


def world_calls() -> list[str]:
    """The fake probe-rs calls made so far."""
    path = os.environ["FAKE_PROBE_RS_LOG"]
    return open(path).read().splitlines() if os.path.exists(path) else []
