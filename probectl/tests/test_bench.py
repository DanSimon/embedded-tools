"""Tests for `Bench`: leases by spec and tags, board list, board and probe, selector resolution, availability, and guarded edits."""

from __future__ import annotations

import json

import pytest

from conftest import SERIAL, World
from probectl import (
    AnyBoardTarget,
    Bench,
    BenchError,
    BoardTarget,
    Busy,
    Locks,
    MatchTarget,
    NotFound,
    NotPresent,
    Overlap,
    ProbeRs,
    ProbeTagTarget,
    ProbeTarget,
)
from probectl.bench import run_env

HOLDER = {"pid": 7, "host": "bench", "repo": "/src/esp32-swd"}
#: Selectors of the four-port probe's ports 0 (dk52-a) and 1 (dk54-a).
SEL0 = f"1209:0001-0:{SERIAL}"
SEL1 = f"1209:0001-1:{SERIAL}"


def test_lease_match_gets_board_and_selector(four_port: Bench) -> None:
    with four_port.lease_match(spec="nrf54l15dk", holder={"project": "acme"}) as lease:
        assert lease.board is not None and lease.board.name == "dk54-a"
        assert lease.selector == f"1209:0001-1:{SERIAL}"
        assert lease.names == ["port/swd4.1"]
        assert [n for n, _ in four_port.status()] == ["port/swd4.1"]
    assert four_port.status() == []


def test_match_pool_takes_next_free_board(four_port: Bench, world: World) -> None:
    world.target(f"1209:0001-2:{SERIAL}", "nRF54L", [0x54B, 0x1])
    four_port.add_board("dk54-b", "nRF54L15", at=("swd4", 2), spec="nrf54l15dk")
    first = four_port.lease_match(spec="nrf54l15dk", holder={})
    second = four_port.lease_match(spec="nrf54l15dk", holder={})
    assert first.board is not None and second.board is not None
    assert (first.board.name, second.board.name) == ("dk54-a", "dk54-b")
    with pytest.raises(Busy, match=r"no free nrf54l15dk board: port/swd4.1 is in use.*port/swd4.2 is in use"):
        four_port.lease_match(spec="nrf54l15dk", holder={})
    first.release()
    second.release()


def test_shared_board_one_lock(four_port: Bench) -> None:
    """A board pool's board and a whole-probe lease of its probe exclude each other."""
    with four_port.lease([ProbeTagTarget({"dut"})], HOLDER) as probe_lease:
        pick = probe_lease.pick()
        assert pick.probe.name == "swd4" and pick.port is None
        assert {n: b.name for n, b in pick.boards.items()} == {0: "dk52-a", 1: "dk54-a"}
        assert sorted(probe_lease.names) == [f"port/swd4.{n}" for n in range(4)]
        with pytest.raises(Busy, match="repo /src/esp32-swd"):
            four_port.lease_match(spec="nrf52833dk", holder={})
    with four_port.lease_match(spec="nrf52833dk", holder={}), pytest.raises(Busy):
        four_port.lease([ProbeTagTarget({"dut"})], HOLDER)


def test_lease_by_board_and_probe_port(four_port: Bench) -> None:
    with four_port.lease_board("dk52-a", {}) as lease:
        assert lease.selector == f"1209:0001-0:{SERIAL}"
    with four_port.lease_probe("swd4", {}, port=3) as lease:
        pick = lease.pick()
        assert pick.board is None and pick.selector == f"1209:0001-3:{SERIAL}"
        assert pick.env() == {
            "PROBECTL_PROBE": "swd4",
            "PROBE_RS_PROBE": f"1209:0001-3:{SERIAL}",
            "PROBECTL_PORT": "swd4.3",
        }
    with pytest.raises(BenchError, match="ports 0-3, not 4"):
        four_port.lease_probe("swd4", {}, port=4)
    four_port.inventory.add_board("loose", "nRF52833_xxAA")
    with pytest.raises(BenchError, match="isn't placed"):
        four_port.lease_board("loose", {})


def test_mixed_lease_rig_lock_and_pool(four_port: Bench) -> None:
    target = MatchTarget("nrf54l15dk")
    with four_port.lease(["rig/nrf54l15", target, "rig/nrf54l15"], {}) as lease:
        assert sorted(lease.names) == ["port/swd4.1", "rig/nrf54l15"]
        assert list(lease.picks) == [target]


def test_options(four_port: Bench, world: World) -> None:
    profile = four_port.options(MatchTarget("nrf54l15dk"))
    assert [(o.key, sorted(o.locks)) for o in profile] == [("dk54-a", ["port/swd4.1"])]
    assert profile[0].pick.board is not None and profile[0].pick.port == 1
    probe = four_port.options(ProbeTagTarget({"dut"}))
    assert [(o.key, sorted(o.locks)) for o in probe] == [("swd4", [f"port/swd4.{n}" for n in range(4)])]
    assert {n: b.name for n, b in probe[0].pick.boards.items()} == {0: "dk52-a", 1: "dk54-a"}
    with pytest.raises(NotFound):
        four_port.options(MatchTarget("nrf5340dk"))
    with pytest.raises(TypeError):
        four_port.options(BoardTarget("dk54-a"))  # type: ignore[arg-type]
    world.unplug(SERIAL)
    four_port.listed(refresh=True)
    with pytest.raises(NotPresent):
        four_port.options(MatchTarget("nrf54l15dk"))


@pytest.fixture
def specs_bench(four_port: Bench, world: World) -> Bench:
    """`four_port` plus a third nRF54L on swd4.2 (`dk54-b`), one on a manual probe (`hand-54`), and an unplaced
    board (`loose-54`), all candidates a board spec need could name."""
    world.target(f"1209:0001-2:{SERIAL}", "nRF54L", [0x54B, 0x1])
    four_port.add_board("dk54-b", "nRF54L15", at=("swd4", 2))
    world.probe("HAND", [0])
    world.target("1209:0001-0:HAND", "nRF54L", [0x54C, 0x1])
    four_port.inventory.add_probe("hand", "1209:0001:HAND", manual=True)
    four_port.add_board("hand-54", "nRF54L15", at=("hand", 0))
    four_port.inventory.add_board("loose-54", "nRF54L15")
    return four_port


def test_any_board_takes_first_free_in_order(specs_bench: Bench) -> None:
    target = AnyBoardTarget(("hand-54", "loose-54", "dk54-b", "dk54-a"), what="chip.model=nrf54l15")
    assert str(target) == "chip.model=nrf54l15 board"
    assert [o.key for o in specs_bench.options(target)] == ["dk54-b", "dk54-a"]  # manual and unplaced skipped
    first = specs_bench.lease([target], HOLDER)
    second = specs_bench.lease([target], HOLDER)
    assert (first.board and first.board.name, second.board and second.board.name) == ("dk54-b", "dk54-a")
    assert first.selector == f"1209:0001-2:{SERIAL}"
    assert first.pick().env()["PROBECTL_BOARD"] == "dk54-b"
    with pytest.raises(Busy, match=r"no free chip.model=nrf54l15 board: port/swd4.2 is in use.*port/swd4.1 is in"):
        specs_bench.lease([target], HOLDER)
    assert [h for _, h in specs_bench.blockers(target)] == [HOLDER, HOLDER]
    first.release()
    assert specs_bench.blockers(target) == []
    second.release()


def test_any_board_identity_is_its_boards_and_what(specs_bench: Bench) -> None:
    """Targets over the same boards for different reasons (`what`) are two pools, and get a board each; with the
    same boards and `what` they're one pool, and share one."""
    a = AnyBoardTarget(("dk54-a", "dk54-b"), what="chip.model=nrf54l15")
    b = AnyBoardTarget(("dk54-a", "dk54-b"), what="chip.series=nrf54")
    assert a != b
    assert AnyBoardTarget(("dk54-a", "dk54-b"), what="chip.model=nrf54l15") == a
    assert hash(AnyBoardTarget(("dk54-a", "dk54-b"), what="chip.model=nrf54l15")) == hash(a)
    assert AnyBoardTarget(("dk54-b", "dk54-a"), what="chip.model=nrf54l15") != a
    with specs_bench.lease([a, b], HOLDER) as lease:
        assert sorted(lease.names) == ["port/swd4.1", "port/swd4.2"]
        assert [p.board.name for p in lease.picks.values() if p.board] == ["dk54-a", "dk54-b"]
    same = AnyBoardTarget(("dk54-a", "dk54-b"), what="chip.model=nrf54l15")
    with specs_bench.lease([a, same], HOLDER) as lease:
        assert lease.names == ["port/swd4.1"]
        assert lease.pick(same).board is not None and lease.pick(same).board.name == "dk54-a"  # type: ignore[union-attr]
    # Different boards behind the same text are still two pools.
    c = AnyBoardTarget(("dk54-b",), what="chip.model=nrf54l15")
    with specs_bench.lease([a, c], HOLDER) as lease:
        assert sorted(lease.names) == ["port/swd4.1", "port/swd4.2"]
        assert [p.board.name for p in lease.picks.values() if p.board] == ["dk54-a", "dk54-b"]


def test_any_board_mixes_with_match_pools(specs_bench: Bench) -> None:
    """A board found by spec and by list is one lock: in one lease the two pools get a board each, and another
    lease holding it makes the list pool take its next board."""
    by_spec = MatchTarget("nrf54l15dk")
    specs = AnyBoardTarget(("dk54-a", "dk54-b"))
    with specs_bench.lease([by_spec, specs], HOLDER) as lease:
        assert sorted(lease.names) == ["port/swd4.1", "port/swd4.2"]
        assert [p.board.name for p in lease.picks.values() if p.board] == ["dk54-a", "dk54-b"]
    with specs_bench.lease([by_spec], HOLDER), specs_bench.lease([specs], HOLDER) as lease:
        assert lease.board is not None and lease.board.name == "dk54-b"


def test_overlapping_board_pools_get_boards_of_their_own(specs_bench: Bench) -> None:
    """Two board pools whose boards overlap never get one board, even when the first's preferred board is the
    second's only one; with no board left for one of them, the lease fails, taking nothing."""
    loose = AnyBoardTarget(("dk54-b", "dk54-a"), what="chip.series=nrf54")
    strict = AnyBoardTarget(("dk54-b",), what="chip.series=nrf54 bmp.model=bmp581")
    with specs_bench.lease([loose, strict], HOLDER) as lease:
        assert lease.pick(loose).board.name == "dk54-a"  # type: ignore[union-attr]
        assert lease.pick(strict).board.name == "dk54-b"  # type: ignore[union-attr]
    other = AnyBoardTarget(("dk54-b", "hand-54"), what="chip.model=nrf54l15")  # hand-54 is on a manual probe
    with pytest.raises(
        Overlap,
        match=r"no chip.model=nrf54l15 board of its own: dk54-b is also wanted for the "
        r"chip.series=nrf54 bmp.model=bmp581 board in the same lease",
    ):
        specs_bench.lease([strict, other], HOLDER, wait=True)
    assert specs_bench.status() == []
    # Busy when another session holds the board the other pool would need.
    with specs_bench.lease([AnyBoardTarget(("dk54-a",))], HOLDER):
        with pytest.raises(Busy, match=r"no free chip.series=nrf54 board: port/swd4.1 is in use"):
            specs_bench.lease([loose, strict], HOLDER)
        assert [n for n, _ in specs_bench.status()] == ["port/swd4.1"]


def test_probe_pool_shares_with_board_pools(four_port: Bench, world: World) -> None:
    """A probe pool may share a port with a board pool (a probe rig and a board rig on it), but two probe pools
    get probes of their own."""
    probe = ProbeTagTarget({"dut"})
    board = MatchTarget("nrf54l15dk")
    with four_port.lease([probe, board], HOLDER) as lease:
        assert lease.pick(board).port == 1 and lease.pick(probe).port is None
    four_port.inventory.set_probe("swd4", add_tags={"other"})
    with pytest.raises(
        Overlap, match="no probe tagged dut, other of its own: swd4 is also wanted for the probe tagged dut"
    ):
        four_port.lease([probe, ProbeTagTarget({"dut", "other"})], HOLDER)


def test_any_board_not_found_and_not_present(specs_bench: Bench, world: World) -> None:
    with pytest.raises(NotFound, match="no board to pick from"):
        specs_bench.options(AnyBoardTarget(()))
    with pytest.raises(
        NotFound, match=r"no bmp.model=bmp581 board \(hand-54, loose-54, gone\) is placed on a non-manual probe"
    ):
        specs_bench.lease([AnyBoardTarget(("hand-54", "loose-54", "gone"), what="bmp.model=bmp581")], HOLDER)
    world.unplug(SERIAL)
    specs_bench.listed(refresh=True)
    target = AnyBoardTarget(("dk54-a", "hand-54", "dk54-b"))
    with pytest.raises(NotPresent, match=r"no board is on a probe that's on USB: dk54-a \(swd4.1\), dk54-b \(swd4.2\)"):
        specs_bench.options(target)
    assert specs_bench.blockers(target) == []
    specs_bench.probe_rs = ProbeRs("/nonexistent/probe-rs")
    with pytest.raises(
        NotPresent, match=r"can't find any board \(dk54-a \(swd4.1\), dk54-b \(swd4.2\)\): probe-rs not"
    ):
        specs_bench.lease([target], HOLDER)


def test_any_board_pick_round_trips(specs_bench: Bench) -> None:
    with specs_bench.lease([AnyBoardTarget(("dk54-b",))], HOLDER) as lease:
        data = json.loads(json.dumps(lease.pick().to_dict()))
    assert data == {"probe": "swd4", "port": 2, "board": "dk54-b", "boards": {}}
    again = specs_bench.pick_from(data)
    assert again.board is not None and again.board.name == "dk54-b" and again.locks == {"port/swd4.2"}


def test_blockers(four_port: Bench, world: World) -> None:
    profile = MatchTarget("nrf54l15dk")
    probe = ProbeTagTarget({"dut"})
    resources = ["rig/a", profile, probe, BoardTarget("dk52-a"), ProbeTarget("swd4", 3)]
    assert all(four_port.blockers(r) == [] for r in resources)
    with Locks(four_port.locks_dir) as other:
        other.acquire(["port/swd4.1", "rig/a"], HOLDER)
        assert four_port.blockers("rig/a") == [("rig/a", HOLDER)]
        assert four_port.blockers(profile) == [("port/swd4.1", HOLDER)]
        assert four_port.blockers(probe) == [("port/swd4.1", HOLDER)]
        assert four_port.blockers(BoardTarget("dk52-a")) == []
        assert four_port.blockers(ProbeTarget("swd4")) == [("port/swd4.1", HOLDER)]
        assert four_port.holder_of("port/swd4.1") == HOLDER
        assert four_port.status() == [("port/swd4.1", HOLDER), ("rig/a", HOLDER)]  # nothing taken by the lookups
    # A pool with a free candidate isn't blocked.
    world.target(f"1209:0001-2:{SERIAL}", "nRF54L", [0x54B, 0x1])
    four_port.add_board("dk54-b", "nRF54L15", at=("swd4", 2), spec="nrf54l15dk")
    with Locks(four_port.locks_dir) as other:
        other.acquire(["port/swd4.1"], HOLDER)
        assert four_port.blockers(profile) == []
        other.acquire(["port/swd4.2"], HOLDER)
        assert four_port.blockers(profile) == [("port/swd4.1", HOLDER), ("port/swd4.2", HOLDER)]
    world.unplug(SERIAL)
    four_port.listed(refresh=True)
    assert four_port.blockers(profile) == []  # not on USB: leasing fails for that instead
    assert four_port.holder_of("port/swd4.1") is None


def test_lookup_errors(four_port: Bench, world: World) -> None:
    with pytest.raises(NotFound, match="no nrf5340dk board is placed on a non-manual probe"):
        four_port.lease_match(spec="nrf5340dk", holder={})
    with pytest.raises(NotFound, match="no probe tagged nope that isn't manual"):
        four_port.lease([ProbeTagTarget({"nope"})], {})
    world.unplug(SERIAL)
    with pytest.raises(NotPresent, match=r"no nrf54l15dk board is on a probe that's on USB: dk54-a \(swd4.1\)"):
        four_port.lease_match(spec="nrf54l15dk", holder={})
    # A board named directly still leases, but its selector can't be resolved.
    with four_port.lease_board("dk54-a", {}) as lease, pytest.raises(NotPresent, match="isn't on USB"):
        _ = lease.selector


def test_pool_skips_absent_probes(four_port: Bench, world: World) -> None:
    four_port.inventory.add_probe("other", "1209:0001:GONE", ports=1)
    four_port.add_board("dk54-0", "nRF54L15", at=("other", 0), spec="nrf54l15dk")
    with four_port.lease_match(spec="nrf54l15dk", holder={}) as lease:
        assert lease.board is not None and lease.board.name == "dk54-a"


def test_single_interface_probe(four_port: Bench, world: World) -> None:
    """A probe running a one-interface build: port 0 is reachable, the others aren't, a probe lease still works."""
    world.unplug(SERIAL)
    world.probe(SERIAL, None)
    with four_port.lease_board("dk52-a", {}) as lease:
        assert lease.selector == f"1209:0001:{SERIAL}"
    with four_port.lease_board("dk54-a", {}) as lease, pytest.raises(NotPresent, match="shows one interface"):
        _ = lease.selector
    with four_port.lease([ProbeTagTarget({"dut"})], {}) as lease:
        assert lease.selector == f"1209:0001:{SERIAL}"


def test_available(four_port: Bench, world: World) -> None:
    assert four_port.available(MatchTarget("nrf54l15dk"))
    assert not four_port.available(MatchTarget("nrf5340dk"))
    assert four_port.available(ProbeTagTarget({"dut"}))
    assert not four_port.available(ProbeTagTarget({"dut", "acme"}))
    world.unplug(SERIAL)
    four_port.listed(refresh=True)
    assert not four_port.available(MatchTarget("nrf54l15dk"))
    assert not four_port.available(ProbeTagTarget({"dut"}))


def test_available_without_probe_rs(four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROBECTL_PROBE_RS", "/nonexistent/probe-rs")
    fresh = Bench.open()
    assert fresh.listed() == []
    assert not fresh.available(MatchTarget("nrf54l15dk"))


def test_probe_rs_failure_is_a_bench_error() -> None:
    """A failed probe-rs command (through `bench.probe_rs`, say) is caught by `except BenchError`, as the rest are."""
    with pytest.raises(BenchError, match="probe-rs not found"):
        ProbeRs("/nonexistent/probe-rs").list_probes()


def test_placement_change_needs_the_ports(four_port: Bench) -> None:
    other = Locks()
    other.acquire(["port/swd4.1"], HOLDER)
    with pytest.raises(Busy, match=r"port/swd4\.1 is in use by pid 7"):
        four_port.place("dk54-a", "swd4", 2)  # its old port is held
    with pytest.raises(Busy):
        four_port.place("dk52-a", "swd4", 1)  # its new port is held
    with pytest.raises(Busy):
        four_port.unplace("dk54-a")
    with pytest.raises(Busy):
        four_port.remove_probe("swd4")
    with pytest.raises(Busy):
        four_port.rename_board("dk54-a", "dk54-z")
    four_port.place("dk52-a", "swd4", 3)  # neither port is held
    other.release()
    assert four_port.status() == []


def test_lease_follows_a_board_that_moved(four_port: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """A board moved between lookup and lock: the lease is retaken on its new port."""
    real_acquire = Locks.acquire
    moved = []

    def acquire(self: Locks, names: object, holder: object, **kwargs: object) -> object:
        if not moved:
            moved.append(True)
            four_port.inventory.place("dk54-a", "swd4", 3)  # behind the lease's back, as another process would
        return real_acquire(self, names, holder, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Locks, "acquire", acquire)
    with four_port.lease([BoardTarget("dk54-a")], {}) as lease:
        assert lease.names == ["port/swd4.3"]
        assert lease.pick().port == 3


def test_read_device_id(four_port: Bench, world: World) -> None:
    """Read directly; a locked chip, whose disabled AP still acknowledges reads, gives None."""
    assert four_port.read_device_id(SEL0, "nRF52833_xxAA") == "0000052a00000001"
    assert four_port.read_device_id(SEL1, "nRF54L15") == "0000054a00000001"
    world.target(SEL0, "nRF52", None, chip="nRF52833_xxAA")
    world.target(SEL1, "nRF54L", None)
    assert four_port.read_device_id(SEL0, "nRF52833_xxAA") is None
    assert four_port.read_device_id(SEL1, "nRF54L15") is None
    assert not [c for c in world.calls() if c.startswith("read")]  # no probe-rs reads


def test_read_device_id_leaves_an_rp2040_alone(four_port: Bench, world: World) -> None:
    """An RP2040's ID can only be read by rebooting it: `read_device_id` doesn't, and gives None."""
    world.target(SEL0, "RP2040", [0x50031519, 0x08968F1C], designer="Raspberry Pi Trading Ltd")
    assert four_port.read_device_id(SEL0, "RP2040") is None
    assert not [c for c in world.calls() if c.startswith(("read", "dap", "rp2040"))]


def test_run_env_adds_the_pick(four_port: Bench) -> None:
    with four_port.lease([ProbeTarget("swd4", 0)], {}) as lease:
        env = run_env(lease.pick(), {"PROBECTL_BOARD": "stale", "PATH": "/bin"})
    assert env["PROBECTL_BOARD"] == "dk52-a" and env["PROBECTL_CHIP"] == "nRF52833_xxAA" and env["PATH"] == "/bin"


def test_missing_probe_rs_is_reported(four_port: Bench) -> None:
    """Without probe-rs, nothing is present, and the bench says why rather than blaming USB."""
    four_port.probe_rs = ProbeRs("/nonexistent/probe-rs")
    assert not four_port.available(MatchTarget("nrf54l15dk"))
    assert four_port.probe_rs_error is not None and "probe-rs not found" in four_port.probe_rs_error
    assert "probe-rs not found" in four_port.not_listed_reason()
    with pytest.raises(NotPresent, match=r"can't find any nrf54l15dk board .*probe-rs not found"):
        four_port.lease([MatchTarget("nrf54l15dk")], HOLDER)
    with pytest.raises(NotPresent, match=r"can't find any probe tagged dut .*probe-rs not found"):
        four_port.lease([ProbeTagTarget({"dut"})], HOLDER)
    four_port.probe_rs = ProbeRs()
    assert four_port.listed(refresh=True)
    assert four_port.probe_rs_error is None


def test_pick_round_trips_by_name(four_port: Bench) -> None:
    """A pick another process rebuilds from `to_dict` has the same probe, port, boards and selector, and no lock."""
    with four_port.lease([MatchTarget("nrf54l15dk"), ProbeTagTarget({"dut"})], HOLDER, wait=False) as lease:
        pass
    board_pick, probe_pick = lease.picks.values()
    assert board_pick.locks == {"port/swd4.1"}
    assert probe_pick.locks == {f"port/swd4.{n}" for n in range(4)}
    other = Bench.open(four_port.inventory.path, create=False)
    try:
        for pick in (board_pick, probe_pick):
            data = json.loads(json.dumps(pick.to_dict()))
            again = other.pick_from(data)
            assert again.probe.name == pick.probe.name and again.port == pick.port
            assert (again.board and again.board.name) == (pick.board and pick.board.name)
            assert {n: b.name for n, b in again.boards.items()} == {n: b.name for n, b in pick.boards.items()}
            assert again.locks == pick.locks
        assert other.pick_from(board_pick.to_dict()).selector == f"1209:0001-1:{SERIAL}"
        assert other.status() == []
    finally:
        other.close()
