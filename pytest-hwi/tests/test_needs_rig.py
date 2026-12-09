"""Tests for needs rigs: `BenchRig(needs=...)` leasing any free board whose spec has the facts (and the tags it asks
for), `rig.spec`, and what the listing, the rig check and a test's error say when nothing fits."""

from __future__ import annotations

import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from probectl import Bench as Inventory
from probectl import Locks
from pytest_hwi import BenchRig, NeedsError

from .conftest import Bench, World

HOLDER = {"pid": 4242, "host": "bench", "repo": "/src/esp32-swd"}
B52_A = [0x52A, 0x1]

#: The spec directory: two nRF52 boards with a sensor, a bare nRF54L15 kit, and two revisions of an nRF54L15 board.
SPECS = {
    "baro52": """
        board:
          product: baro52
          profile: baro52
        chip:
          mfg: nordic
          series: nrf52
          model: nrf52833
        rust:
          target: thumbv7em-none-eabihf
          features: nrf52833
        bmp:
          model: bmp581
          interface: I2C
          instance: TWISPI1
          irq: TWISPI1
          addr: 0x46
        """,
    "nano390": """
        board:
          product: nano390
        chip:
          series: nrf52
          model: nrf52840
        bmp:
          model: bmp390
          addr: 0x77
        """,
    "dk54": """
        board:
          product: dk54
        chip:
          series: nrf54
          model: nrf54l15
        """,
    "baro54": """
        board:
          product: baro54
          profile: baro54
        chip:
          series: nrf54
          model: nrf54l15
        bmp:
          model: bmp581
          addr: 0x46
        """,
    "baro54b": """
        board:
          product: baro54
          profile: baro54b
        chip:
          series: nrf54
          model: nrf54l15
        bmp:
          model: bmp581
          addr: 0x47
        """,
}

#: Needs rigs for a pytester suite. `baro` is two rigs; the rest show what happens when nothing fits.
RIGS = """
from pytest_hwi.bench import BenchRig


class Baro(BenchRig):
    def detect(self):
        log("detect", self.name, self.selector, self.spec.name)
        return True

    def open(self):
        return self


bmp581 = Baro("bmp581", needs="bmp.model=bmp581 chip.series=nrf52", description="BMP581 on an nRF52")
bmp390 = Baro("bmp390", needs={"bmp.model": "bmp390"})
baro = rig_fixture(bmp581, bmp390)
nrf52 = rig_fixture(Baro("nrf52", needs="chip.series=nrf52"))
nrf54 = rig_fixture(Baro("nrf54", needs="chip.model=nrf54l15"))
bmp280 = rig_fixture(Baro("bmp280", needs="bmp.model=bmp280"))
odd = rig_fixture(Baro("odd", needs="bmp.model=bmp390 chip.series=nrf54"))
bmp581_54 = rig_fixture(Baro("bmp581_54", needs="bmp.model=bmp581 chip.series=nrf54"))
"""

TESTS = """
from probectl import Locks

EXPECTED = {"bmp581": ("b52-a", "swd4.0", "baro52", "0x46"), "bmp390": ("nano-a", "swd4.2", "nano390", "0x77")}

def test_baro(baro):
    got = (baro.board.name, baro.port, baro.spec.name, baro.spec["bmp.addr"])
    assert got == EXPECTED[baro.name]
    assert baro.spec.facts["chip.series"] == "nrf52"
    assert "project" not in dict(Locks().status())[f"port/{baro.port}"]
"""


@pytest.fixture
def specs(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A spec directory with `SPECS`, named by `BOARDSPEC_DIR`."""
    directory = tmp_path_factory.mktemp("specs")
    for name, text in SPECS.items():
        (directory / f"{name}.yaml").write_text(textwrap.dedent(text))
    monkeypatch.setenv("BOARDSPEC_DIR", str(directory))
    return directory


@pytest.fixture
def inventory(world: World) -> Iterator[Inventory]:
    """swd4 on USB (b52-a, dk54-a, nano-a, b52-c on ports 0-3), swd5 not on USB (b54-a), a manual probe on USB
    (b54-b), an unplaced b52-b, and a board with a spec that has no file. b52-c is tagged erase."""
    world.probe("SER1", [0, 1, 2, 3])
    world.probe("HAND", [0])
    world.target("1209:0001-0:SER1", "nRF52", B52_A)
    bench = Inventory.open()
    bench.inventory.add_probe("swd4", "1209:0001:SER1", ports=4)
    bench.inventory.add_probe("swd5", "1209:0001:SER2", ports=2)
    bench.inventory.add_probe("hand", "1209:0001:HAND", manual=True)

    def board(name: str, chip: str, spec: str, at: tuple[str, int] | None = None, **fields: object) -> None:
        bench.add_board(name, chip, at=at, spec=spec, **fields)

    board("b52-c", "nRF52833_xxAA", "baro52", ("swd4", 3), tags={"erase"})
    board("b52-a", "nRF52833_xxAA", "baro52", ("swd4", 0), device_id="0000052a00000001")
    board("dk54-a", "nRF54L15", "dk54", ("swd4", 1))
    board("nano-a", "nRF52840_xxAA", "nano390", ("swd4", 2))
    board("b54-a", "nRF54L15", "baro54", ("swd5", 0))
    board("b54-b", "nRF54L15", "baro54b", ("hand", 0))
    board("b52-b", "nRF52833_xxAA", "baro52")
    board("ghost-a", "nRF52833_xxAA", "ghost", ("swd5", 1))
    yield bench
    bench.close()


@pytest.fixture
def suite(bench: Bench, inventory: Inventory, specs: Path) -> Bench:
    """A suite with the needs rigs and `TESTS`."""
    bench.conftest(RIGS)
    bench.pytester.makepyfile(TESTS)
    return bench


def test_needs_rigs_get_fitting_boards(suite: Bench) -> None:
    """Each rig leases the first free board whose spec has its facts, and reads the spec in `detect` and the test;
    the rigs nothing fits are deselected."""
    result = suite.pytester.runpytest()
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(["pytest-hwi: not on this machine, so deselected: bmp280, bmp581_54, odd"])
    assert "detect bmp581 1209:0001-0:SER1 baro52" in suite.events()
    assert "detect bmp390 1209:0001-2:SER1 nano390" in suite.events()
    assert Locks().status() == []


def test_needs_match_facts_a_spec_inherits(suite: Bench, specs: Path) -> None:
    """A spec built on a building block (`extends`) is matched on its composed facts, and the block, in a subfolder,
    is no board: nano390's chip facts come from `chips/nrf52840`."""
    (specs / "chips").mkdir()
    (specs / "chips" / "nrf52840.yaml").write_text("chip:\n  series: nrf52\n  model: nrf52840\n")
    (specs / "nano390.yaml").write_text(
        "extends: chips/nrf52840\nboard:\n  product: nano390\nbmp:\n  model: bmp390\n  addr: 0x77\n"
    )
    suite.conftest(RIGS + "n52840 = rig_fixture(Baro('n52840', needs='chip.model=nrf52840'))\n")
    suite.pytester.makepyfile(
        test_parent="""
        def test_parent(n52840):
            assert (n52840.board.name, n52840.spec.name) == ("nano-a", "nano390")
            assert n52840.spec.origin("chip.model") == "chips/nrf52840"
        """
    )
    result = suite.pytester.runpytest("test_parent.py")
    result.assert_outcomes(passed=1)
    assert "detect n52840 1209:0001-2:SER1 nano390" in suite.events()


def test_a_busy_candidate_is_skipped(suite: Bench) -> None:
    suite.pytester.makepyfile(
        test_busy="def test_next(baro):\n    assert baro.name != 'bmp581' or baro.board.name == 'b52-c'\n"
    )
    with Locks() as other:
        other.acquire(["port/swd4.0"], HOLDER)
        result = suite.pytester.runpytest("test_busy.py")
    result.assert_outcomes(passed=2)


def test_every_candidate_busy_stops_the_run(suite: Bench) -> None:
    with Locks() as other:
        other.acquire(["port/swd4.0", "port/swd4.3"], HOLDER)
        result = suite.pytester.runpytest()
    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(["*no free bmp.model=bmp581 chip.series=nrf52 board: port/swd4.0 is in use by*"])


def test_overlapping_needs_rigs_get_boards_of_their_own(suite: Bench) -> None:
    """Rigs whose candidates overlap each get a board of their own: `nrf52` fits every nRF52 board, but bmp390 has
    nano-a and bmp581 b52-a, so it gets b52-c."""
    suite.pytester.makepyfile(
        test_both="""
        def test_both(nrf52, baro):
            expected = {"bmp581": "b52-a", "bmp390": "nano-a"}[baro.name]
            assert (baro.board.name, nrf52.board.name) == (expected, "b52-c")
        """
    )
    result = suite.pytester.runpytest("test_both.py")
    result.assert_outcomes(passed=2)


def test_overlapping_needs_rigs_busy_or_too_few_boards(suite: Bench) -> None:
    """With a board another session holds, the run is busy (and `--hwi-wait` would wait); with fewer fitting boards
    than rigs, it fails at once, saying which rig's boards ran out."""
    suite.conftest(RIGS + "addr46 = rig_fixture(Baro('addr46', needs='bmp.addr=0x46'))\n")
    suite.pytester.makepyfile(test_both="def test_both(nrf52, baro):\n    pass\n")
    with Locks() as other:
        other.acquire(["port/swd4.3"], HOLDER)
        result = suite.pytester.runpytest("test_both.py")
    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(["*no free chip.series=nrf52 board: port/swd4.3 is in use by pid 4242*"])
    suite.pytester.makepyfile(test_both="def test_all(nrf52, baro, addr46):\n    pass\n")
    result = suite.pytester.runpytest("test_both.py", "--hwi-wait")
    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(
        [
            "*couldn't lease the rigs' hardware: no chip.series=nrf52 board of its own: nano-a, b52-a, b52-c are also"
            " wanted for the bmp.addr=0x46 board and the bmp.model=bmp390 board and the bmp.model=bmp581"
            " chip.series=nrf52 board in the same lease, and each gets its own*"
        ]
    )
    assert Locks().status() == []


def test_needs_rigs_with_the_same_candidates_get_boards_of_their_own(suite: Bench) -> None:
    """Rigs with different needs get a board each even when the same boards fit both (`chip.model=nrf52833` and
    bmp581's needs both fit just b52-a and b52-c); rigs with the same needs, in any order, share one. With more
    such rigs than boards, the run stops at once."""
    suite.conftest(
        RIGS
        + """
n52833 = rig_fixture(Baro("n52833", needs="chip.model=nrf52833"))
same581 = rig_fixture(Baro("same581", needs="chip.series=nrf52 bmp.model=bmp581"))
addr52 = rig_fixture(Baro("addr52", needs="bmp.addr=0x46 chip.series=nrf52"))
"""
    )
    suite.pytester.makepyfile(
        test_both="""
        def test_both(n52833, same581, baro):
            if baro.name == "bmp581":
                assert (baro.board.name, same581.board.name, n52833.board.name) == ("b52-a", "b52-a", "b52-c")
        """
    )
    result = suite.pytester.runpytest("test_both.py")
    result.assert_outcomes(passed=2)
    suite.pytester.makepyfile(test_both="def test_all(n52833, baro, addr52):\n    pass\n")
    result = suite.pytester.runpytest("test_both.py")
    assert result.ret == pytest.ExitCode.INTERRUPTED
    result.stdout.fnmatch_lines(["*couldn't lease the rigs' hardware: no * board of its own: b52-a, b52-c are also*"])
    assert Locks().status() == []


def test_listing_shows_candidates_and_why_nothing_fits(suite: Bench, specs: Path) -> None:
    with Locks() as other:
        other.acquire(["port/swd4.2"], HOLDER)
        result = suite.pytester.runpytest("--hwi-rigs", "?")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(
        [
            "  bmp280                           0 tests   not on this machine",
            f"              no spec has bmp.model=bmp280 (bmp.model is bmp390 or bmp581 in the 5 specs in {specs})",
            "  bmp390                            1 test   selected",
            "              bmp.model=bmp390: nano-a on swd4.2 (nano390), held by pid 4242 *",
            "  bmp581      BMP581 on an nRF52    1 test   selected",
            "              bmp.model=bmp581 chip.series=nrf52: b52-a on swd4.0 (baro52), free;"
            " b52-c on swd4.3 (baro52), free",
            "  bmp581_54                        0 tests   not on this machine",
            "              baro54, baro54b fit, but no baro54 or baro54b board can be leased:"
            " b54-a (swd5.0, probe not on USB), b54-b (hand.0, manual probe)",
            "  nrf52                            0 tests   selected",
            "              chip.series=nrf52: nano-a on swd4.2 (nano390), held by pid 4242 *;"
            " b52-a on swd4.0 (baro52), free; b52-c on swd4.3 (baro52), free",
            "  nrf54                            0 tests   selected",
            "              chip.model=nrf54l15: dk54-a on swd4.1 (dk54), free",
            "  odd                              0 tests   not on this machine",
            "              no spec has all of bmp.model=bmp390 chip.series=nrf54"
            " (bmp.model=bmp390: nano390; chip.series=nrf54: baro54, baro54b, dk54)",
        ]
    )


def test_listing_names_unloadable_specs_and_unused_specs(suite: Bench, specs: Path) -> None:
    (specs / "baro9.yaml").write_text("bmp:\n  pins: [1, 2]\n")
    (specs / "lonely.yaml").write_text("chip:\n  model: nrf9160\n")
    (specs / "tabbed.yaml").write_text("chip:\n\tmodel: nrf9160\n")
    suite.conftest(RIGS + "nrf91 = rig_fixture(Baro('nrf91', needs='chip.model=nrf9160'))\n")
    result = suite.pytester.runpytest("--hwi-rigs", "?")
    skipped = " skipped baro9.yaml: bmp.pins: lists aren't allowed; skipped tabbed.yaml: line 2, column 1: tabs aren't allowed"
    result.stdout.fnmatch_lines(
        [
            "              no spec has bmp.model=bmp280 (bmp.model is bmp390 or bmp581 in the 6 specs in *);" + skipped,
            "              lonely fits, but no board has spec lonely (`probectl board set BOARD --spec lonely`);"
            + skipped,
        ]
    )


def test_explicitly_selected_rig_says_why_it_has_no_board(suite: Bench) -> None:
    suite.pytester.makepyfile(test_more="def test_odd(bmp280):\n    pass\n")
    result = suite.pytester.runpytest("--hwi-rigs", "bmp280,bmp581")
    result.assert_outcomes(passed=1, errors=1, deselected=1)
    result.stdout.fnmatch_lines(
        ["*RigUnavailable: rig bmp280's hardware wasn't leased: no spec has bmp.model=bmp280 (bmp.model is*"]
    )


def test_unset_spec_dir_leaves_needs_rigs_out(suite: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOARDSPEC_DIR")
    result = suite.pytester.runpytest()
    result.assert_outcomes(deselected=2)
    result = suite.pytester.runpytest("--hwi-rigs", "bmp581")
    result.assert_outcomes(errors=1, deselected=1)
    result.stdout.fnmatch_lines(["*rig bmp581's hardware wasn't leased: BOARDSPEC_DIR isn't set: point it at*"])
    result = suite.pytester.runpytest("--hwi-rigs", "?")
    result.stdout.fnmatch_lines(["              BOARDSPEC_DIR isn't set: point it at the directory of board specs"])


def test_relative_spec_dir_leaves_needs_rigs_out(suite: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDSPEC_DIR", "specs")
    result = suite.pytester.runpytest()
    result.assert_outcomes(deselected=2)
    result = suite.pytester.runpytest("--hwi-rigs", "?")
    result.stdout.fnmatch_lines(['              BOARDSPEC_DIR must be an absolute path, not "specs"'])


def test_check_names_the_spec(suite: Bench) -> None:
    result = suite.pytester.runpytest("--hwi-check")
    assert result.ret == pytest.ExitCode.OK
    result.stdout.fnmatch_lines(
        [
            "  bmp390      ready (nano-a on swd4.2 (nano390))",
            "  bmp581      ready (b52-a on swd4.0 (baro52), device ID checked)",
        ]
    )


def test_workers_read_the_picked_boards_spec(bench: Bench, inventory: Inventory, specs: Path) -> None:
    """Under -n, each worker gets the controller's pick and loads that board's spec itself."""
    pytest.importorskip("xdist")
    bench.conftest(RIGS, subdir="hwtests")
    (bench.path / "hwtests" / "test_hw.py").write_text(TESTS)
    result = bench.pytester.runpytest("-n", "2", "hwtests")
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(["pytest-hwi: 2 partitions run in parallel: bmp581, bmp390"])
    assert Locks().status() == []


def test_needs_and_tags_narrow_together(suite: Bench) -> None:
    """A rig with needs and tags takes only fitting boards with every tag, and its pool is apart from the same needs
    without tags."""
    suite.conftest(
        RIGS
        + """
erase52 = rig_fixture(Baro("erase52", needs="chip.series=nrf52", tags={"erase"}))
never = rig_fixture(Baro("never", needs="chip.series=nrf52", tags={"erase", "never"}))
"""
    )
    suite.pytester.makepyfile(
        test_tags="""
        def test_tags(erase52, nrf52):
            assert erase52.board.name == "b52-c" and erase52.spec.name == "baro52"
            assert nrf52.board.name == "nano-a"
        """
    )
    result = suite.pytester.runpytest("test_tags.py")
    result.assert_outcomes(passed=1)
    result = suite.pytester.runpytest("--hwi-rigs", "?")
    result.stdout.fnmatch_lines(
        [
            "              chip.series=nrf52 tagged erase: b52-c on swd4.3 (baro52), free",
            "              nano390, baro52 fit, but no nano390 or baro52 board is tagged erase, never"
            " (`probectl board set BOARD --tag erase --tag never`)",
        ]
    )


def test_tag_rig_has_its_boards_spec(suite: Bench) -> None:
    """A rig by tags alone has the spec of the board it got."""
    suite.conftest(RIGS + "erase = rig_fixture(Baro('erase', tags={'erase'}))\n")
    suite.pytester.makepyfile(test_erase="def test_erase(erase):\n    assert erase.spec['bmp.addr'] == '0x46'\n")
    suite.pytester.runpytest("test_erase.py").assert_outcomes(passed=1)
    assert "detect erase 1209:0001-3:SER1 baro52" in suite.events()


def test_rig_arguments() -> None:
    class Board(BenchRig[None]):
        def detect(self) -> bool:
            return True

        def open(self) -> None:
            return None

    needs = Board("needs", needs="chip.model=nrf54l15")
    with pytest.raises(RuntimeError, match="holds no lease"):
        _ = needs.spec
    assert Board("both", needs="chip.model=nrf54l15", tags=["a", "b"]).tags == {"a", "b"}
    with pytest.raises(ValueError, match="probe_tags alone"):
        Board("probe", needs="chip.model=nrf54l15", probe_tags={"dut"})
    with pytest.raises(NeedsError):
        Board("bad", needs="chip.model")
