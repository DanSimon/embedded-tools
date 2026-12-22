"""Tests for `scan`: verifying, moving known boards, identifying unknown ones, and what it leaves alone."""

from __future__ import annotations

import pytest

from conftest import SERIAL, World
from probectl import Bench, ExistingBoard, Locks, NewBoard, PortResult, ProbeRs, rp2040, scan
from probectl.scan import Found, board_candidates, chip_candidates, suggest_name

SEL = "1209:0001-{}:" + SERIAL


def outcomes(report: object) -> dict[str, str]:
    return {r.port: r.outcome for r in report.ports}  # type: ignore[attr-defined]


def test_verifies_known_boards(four_port: Bench, world: World) -> None:
    report = scan(four_port)
    assert outcomes(report) == {"swd4.0": "verified", "swd4.1": "verified", "swd4.2": "empty", "swd4.3": "empty"}
    assert not report.needs_attention
    placement = four_port.inventory.board("dk54-a").placement
    assert placement is not None and placement.verified_at is not None
    assert not report.unknown and not report.absent


def test_moves_known_board(four_port: Bench, world: World) -> None:
    world.remove(SEL.format(1))
    world.target(SEL.format(3), "nRF54L", [0x54A, 0x1])
    report = scan(four_port)
    assert outcomes(report)["swd4.3"] == "moved"
    assert "moved dk54-a (nrf54l15dk) here from swd4.1" in report.ports[3].message
    assert report.ports[3].spec == "nrf54l15dk"
    placement = four_port.inventory.board("dk54-a").placement
    assert placement is not None and placement.port == 3
    assert outcomes(report)["swd4.1"] == "empty"
    assert report.ports[1].message == "nothing answers; dk54-a (nrf54l15dk) is on swd4.3 now"


def test_swapped_boards(four_port: Bench, world: World) -> None:
    world.target(SEL.format(0), "nRF54L", [0x54A, 0x1])
    world.target(SEL.format(1), "nRF52", [0x52A, 0x1], chip="nRF52833_xxAA")
    scan(four_port)
    assert four_port.inventory.board_at("swd4", 0).name == "dk54-a"  # type: ignore[union-attr]
    assert four_port.inventory.board_at("swd4", 1).name == "dk52-a"  # type: ignore[union-attr]


def test_dry_run_changes_nothing(four_port: Bench, world: World) -> None:
    world.target(SEL.format(3), "nRF54L", [0x54A, 0x1])
    world.remove(SEL.format(1))
    report = scan(four_port, dry_run=True)
    assert outcomes(report)["swd4.3"] == "moved" and report.ports[3].message.startswith("would move")
    assert four_port.inventory.board("dk54-a").placement.port == 1  # type: ignore[union-attr]


def test_unknown_board_needs_identifying(four_port: Bench, world: World) -> None:
    world.target(SEL.format(2), "nRF54L", [0x777, 0x1])
    report = scan(four_port)
    assert outcomes(report)["swd4.2"] == "identify"
    assert "unknown board: nRF54L15, device ID 0000077700000001" in report.ports[2].message
    assert [r.port for r in report.needs_attention] == ["swd4.2"]


def test_identify_new_board(four_port: Bench, world: World) -> None:
    world.target(SEL.format(2), "nRF54L", [0x777, 0x1])
    asked: list[Found] = []

    def identify(found: Found, candidates: object) -> NewBoard:
        asked.append(found)
        return NewBoard("dk54-c", found.chip or "?", "spare", "widget5_1", frozenset({"ci"}))

    report = scan(four_port, identify=identify)
    assert outcomes(report)["swd4.2"] == "identified"
    assert report.ports[2].message.startswith("added new board dk54-c (widget5_1): nRF54L15")
    assert report.ports[2].spec == "widget5_1"
    board = four_port.inventory.board("dk54-c")
    assert board.device_id == "0000077700000001" and (board.spec, board.tags) == ("widget5_1", {"ci"})
    assert board.placement is not None and board.placement.port == 2
    assert [f.port_name for f in asked] == ["swd4.2"]
    assert asked[0].chip == "nRF54L15"


def test_identify_existing_board_stores_its_id(four_port: Bench, world: World) -> None:
    four_port.inventory.add_board("old54", "nRF54L15", spec="nrf54l15dk")
    world.target(SEL.format(2), "nRF54L", [0x888, 0x1])
    seen: list[list[str]] = []

    def identify(found: Found, candidates: list) -> ExistingBoard:  # type: ignore[type-arg]
        seen.append([b.name for b in candidates])
        return ExistingBoard("old54")

    scan(four_port, identify=identify)
    assert seen == [["old54"]]
    board = four_port.inventory.board("old54")
    assert board.device_id == "0000088800000001" and board.placement is not None and board.placement.port == 2


def test_locked_nrf52_keeps_recorded_board(four_port: Bench, world: World) -> None:
    """A locked nRF52 answers, but its disabled AP 0 can't read memory: a board recorded there stays, unverified, and
    the message says the debug port looks locked."""
    world.target(SEL.format(0), "nRF52", None)
    report = scan(four_port)
    assert outcomes(report)["swd4.0"] == "unverified"
    locked = "debug port most likely locked: AP 0 isn't a MEM-AP (IDR 0x23000000)"
    assert report.ports[0].message == f"dk52-a (nrf52833dk), unverified ({locked})"
    assert report.ports[0].locked == locked
    assert four_port.inventory.board_at("swd4", 0).name == "dk52-a"  # type: ignore[union-attr]
    world.target(SEL.format(3), "nRF52", None)
    report = scan(four_port, ["swd4.3"])
    assert outcomes(report) == {"swd4.3": "locked"}  # nothing recorded there
    assert report.ports[0].message == f"unknown board: unknown chip, {locked}"
    assert not [c for c in world.calls() if c.startswith(("info", "read"))]  # nothing more tried through probe-rs


APPROTECT = "debug port locked (APPROTECT); erase-all to unlock"


def test_locked_nrf54l_keeps_recorded_board(four_port: Bench, world: World) -> None:
    """A locked nRF54L15 is known by its CTRL-AP's part number: the nRF54L15 recorded there stays, unverified."""
    world.target(SEL.format(1), "nRF54L", None)
    report = scan(four_port, ["swd4.1"])
    assert outcomes(report) == {"swd4.1": "unverified"}
    assert report.ports[0].message == f"dk54-a (nrf54l15dk), unverified ({APPROTECT})"
    assert report.ports[0].locked == APPROTECT
    assert not [c for c in world.calls() if c.startswith(("info", "read"))]


def test_locked_nrf54l_isnt_the_recorded_nrf52(four_port: Bench, world: World) -> None:
    """A locked nRF54L15 where an nRF52833 is recorded: its part number rules that board out, but the board stays
    recorded."""
    world.target(SEL.format(0), "nRF54L", None)
    report = scan(four_port, ["swd4.0"])
    assert outcomes(report) == {"swd4.0": "locked"}
    assert report.ports[0].message == (
        f"unknown board: nRF54L15, {APPROTECT}; could be nRF54L15; dk52-a (nrf52833dk) is recorded here"
    )
    found = report.ports[0].found
    assert found is not None and found.chip == "nRF54L15" and found.suggested_name == "nrf54l15-1"
    assert found.identity.device_code == 0x01C and found.identity.family == "nRF54L"
    assert four_port.inventory.board_at("swd4", 0).name == "dk52-a"  # type: ignore[union-attr]


def test_locked_nrf54l_isnt_identified(four_port: Bench, world: World) -> None:
    """A locked nRF54L15 is never sent to identify, even with an identify callback: it's reported locked and needs
    attention, and nothing changes."""
    world.target(SEL.format(2), "nRF54L", None)
    asked: list[Found] = []

    def identify(found: Found, candidates: object) -> NewBoard:
        asked.append(found)
        return NewBoard("dk54-b", found.chip or "?")

    report = scan(four_port, ["swd4.2"], identify=identify)
    assert outcomes(report) == {"swd4.2": "locked"}
    assert report.ports[0].locked == APPROTECT and not report.ports[0].changes
    assert [r.port for r in report.needs_attention] == ["swd4.2"]
    assert not asked
    assert "dk54-b" not in [b.name for b in four_port.inventory.boards()]
    assert four_port.inventory.board_at("swd4", 2) is None


def test_unlocked_chip_isnt_reported_locked(four_port: Bench, world: World) -> None:
    """After an erase-all, the nRF54L15's device ID reads again, and the port isn't reported locked."""
    world.target(SEL.format(1), "nRF54L", None)
    scan(four_port, ["swd4.1"])
    world.target(SEL.format(1), "nRF54L", [0x54A, 0x1])
    report = scan(four_port, ["swd4.1"])
    assert outcomes(report) == {"swd4.1": "verified"} and report.ports[0].locked is None


def test_other_vendors_chip_replaces_recorded_board(four_port: Bench, world: World) -> None:
    """A chip of another vendor, with no readable ID, where a Nordic board is recorded: it isn't that board."""
    world.target(SEL.format(0), "STM32", None, designer="STMicroelectronics", device_code=0x413)
    report = scan(four_port)
    assert outcomes(report)["swd4.0"] == "identify"
    assert (
        "unknown STMicroelectronics chip, device code 0x413, Cortex-M0+, device ID unreadable; "
        "dk52-a (nrf52833dk) is recorded here" in report.ports[0].message
    )
    assert not [c for c in world.calls() if c.startswith("read")]  # no Nordic ID read tried

    def identify(found: Found, candidates: object) -> NewBoard:
        return NewBoard("f4-a", "STM32F407VG")

    assert outcomes(scan(four_port, identify=identify))["swd4.0"] == "identified"
    assert four_port.inventory.board_at("swd4", 0).name == "f4-a"  # type: ignore[union-attr]
    assert four_port.inventory.board("dk52-a").placement is None
    # Recorded now, it stays (unverified), and a Nordic chip in its place is seen not to be it.
    assert outcomes(scan(four_port))["swd4.0"] == "unverified"
    world.target(SEL.format(0), "nRF52", None)
    assert outcomes(scan(four_port))["swd4.0"] == "locked"


def test_no_answer_and_clear_empty(four_port: Bench, world: World) -> None:
    world.remove(SEL.format(0))
    report = scan(four_port)
    assert outcomes(report)["swd4.0"] == "no-answer"
    assert four_port.inventory.board("dk52-a").placement is not None
    report = scan(four_port, clear_empty=True)
    assert outcomes(report)["swd4.0"] == "cleared"
    assert four_port.inventory.board("dk52-a").placement is None


def test_skips_held_ports(four_port: Bench, world: World) -> None:
    other = Locks()
    other.acquire(["port/swd4.1"], {"pid": 99, "project": "acme"})
    report = scan(four_port)
    assert outcomes(report)["swd4.1"] == "held"
    assert "pid 99" in report.ports[1].message
    assert not any("0001-1" in call for call in world.calls() if not call.startswith("list"))
    other.release()


def test_move_blocked_by_held_old_port(four_port: Bench, world: World) -> None:
    world.target(SEL.format(3), "nRF54L", [0x54A, 0x1])  # dk54-a shows up on port 3...
    other = Locks()
    other.acquire(["port/swd4.1"], {"pid": 99})  # ...while someone holds its recorded port
    report = scan(four_port, ["swd4.3"])
    assert outcomes(report) == {"swd4.3": "blocked"}
    assert report.needs_attention
    other.release()


def test_absent_and_unknown_probes(four_port: Bench, world: World) -> None:
    four_port.inventory.add_probe("hand", "1366:0101:J1", manual=True)
    world.probe("NEW1", [0, 1])
    report = scan(four_port)
    assert [p.name for p in report.absent] == ["hand"]
    assert list(report.unknown) == ["1209:0001:NEW1"]


def test_add_unknown_probe(four_port: Bench, world: World) -> None:
    world.probe("NEW1", [0, 1])
    world.remove(SEL.format(0))  # dk52-a moved from the bench probe to the new one
    world.target("1209:0001-1:NEW1", "nRF52", [0x52A, 0x1], chip="nRF52833_xxAA")
    report = scan(four_port, add_probe=lambda base, entries: ("swd2", False))
    assert report.added == ["swd2"]
    assert four_port.inventory.probe("swd2").ports == 2
    assert four_port.inventory.board("dk52-a").placement.port_name == "swd2.1"  # type: ignore[union-attr]


def test_grows_port_count(four_port: Bench, world: World) -> None:
    """A probe recorded with fewer ports than the interfaces it shows gets the rest, and scan reads them."""
    four_port.inventory.set_probe("swd4", ports=2)
    world.target(SEL.format(3), "nRF54L", [0x777, 0x1])
    report = scan(four_port)
    assert report.resized == [("swd4", 2, 4)]
    assert four_port.inventory.probe("swd4").ports == 4
    assert list(outcomes(report)) == [f"swd4.{n}" for n in range(4)]
    assert outcomes(report)["swd4.3"] == "identify"


def test_grows_port_count_before_resolving_only(four_port: Bench, world: World) -> None:
    """Scanning a port the inventory doesn't have yet, but the probe shows, works on the first scan."""
    four_port.inventory.set_probe("swd4", ports=2)
    report = scan(four_port, ["swd4.3"])
    assert report.resized == [("swd4", 2, 4)] and list(outcomes(report)) == ["swd4.3"]
    assert four_port.inventory.probe("swd4").ports == 4


def test_dry_run_reports_growth_only(four_port: Bench, world: World) -> None:
    """A dry run reports the growth, records nothing, and reads only the recorded ports."""
    four_port.inventory.set_probe("swd4", ports=2)
    report = scan(four_port, dry_run=True)
    assert report.resized == [("swd4", 2, 4)]
    assert four_port.inventory.probe("swd4").ports == 2
    assert list(outcomes(report)) == ["swd4.0", "swd4.1"]


def test_never_shrinks_port_count(four_port: Bench, world: World) -> None:
    """A probe showing fewer interfaces than its ports keeps its count."""
    four_port.inventory.set_probe("swd4", ports=6)
    report = scan(four_port)
    assert not report.resized and four_port.inventory.probe("swd4").ports == 6


def test_grows_only_probes_in_scope(four_port: Bench, world: World) -> None:
    """A probe that `only` leaves out keeps its count."""
    world.probe("TWO", [0, 1])
    four_port.inventory.add_probe("swd2", "1209:0001:TWO", ports=1)
    four_port.inventory.set_probe("swd4", ports=2)
    report = scan(four_port, ["swd2"])
    assert report.resized == [("swd2", 1, 2)]
    assert four_port.inventory.probe("swd4").ports == 2


def test_scan_only_some_ports(four_port: Bench, world: World) -> None:
    assert list(outcomes(scan(four_port, ["swd4.1"]))) == ["swd4.1"]
    assert list(outcomes(scan(four_port, ["swd4"]))) == [f"swd4.{n}" for n in range(4)]


def test_missing_probe_rs_scans_nothing(four_port: Bench) -> None:
    four_port.probe_rs = ProbeRs("/nonexistent/probe-rs")
    report = scan(four_port)
    assert report.probe_rs_error is not None and "probe-rs not found" in report.probe_rs_error
    assert not report.ports and not report.absent
    assert four_port.inventory.board("dk54-a").placement is not None


def test_verifying_takes_one_direct_attach(four_port: Bench, world: World) -> None:
    """A known Nordic board on its port is read directly, once, with no probe-rs attach."""
    scan(four_port, ["swd4.1"])
    calls = [c for c in world.calls() if not c.startswith("list")]
    assert calls == [f"dap {SEL.format(1)}"]


def test_scan_records_the_dpidr(four_port: Bench, world: World) -> None:
    assert four_port.inventory.board("dk54-a").dpidr is None
    scan(four_port)
    assert four_port.inventory.board("dk54-a").dpidr == 0x6BA02477
    four_port.inventory.set_board("dk52-a", dpidr=0x1234)
    scan(four_port)
    assert four_port.inventory.board("dk52-a").dpidr == 0x1234  # a recorded value isn't replaced


def test_other_probes_go_through_probe_rs(world: World, bench: Bench) -> None:
    """A probe probectl can't talk to directly (a J-Link) keeps the probe-rs path."""
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    world.target("1366:0101:J1", "nRF52", [0x52A, 0x1], chip="nRF52833_xxAA")
    bench.inventory.add_probe("jlink", "1366:0101:J1")
    bench.add_board("dk52-a", "nRF52833_xxAA", at=("jlink", 0), device_id="0000052a00000001")
    assert outcomes(scan(bench)) == {"jlink.0": "verified"}
    calls = [c.split()[0] for c in world.calls() if not c.startswith("list")]
    assert calls == ["info", "read"]


def test_no_direct_reads_falls_back_to_probe_rs(
    four_port: Bench, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DAP_UNAVAILABLE", "libusb isn't installed")
    report = scan(four_port, ["swd4.0"])
    assert outcomes(report) == {"swd4.0": "verified"}
    assert report.warnings == ["swd4.0: no direct reads (libusb isn't installed); used probe-rs"]


def test_probe_failure_before_the_target_falls_back_to_probe_rs(
    four_port: Bench, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe that fails before asking the target (DAP_Connect here) isn't taken for a target that answered."""
    monkeypatch.setenv("FAKE_DAP_CONNECT_FAILS", "1")
    report = scan(four_port, ["swd4.0", "swd4.2"])
    assert outcomes(report) == {"swd4.0": "verified", "swd4.2": "empty"}
    assert report.warnings == [
        "swd4.0: no direct reads (the probe can't connect in SWD mode); used probe-rs",
        "swd4.2: no direct reads (the probe can't connect in SWD mode); used probe-rs",
    ]


#: The UID of stm32g030-1, as measured.
G030_UID = [0x00360070, 0x4E325006, 0x20373830]


@pytest.fixture
def g0(four_port: Bench, world: World) -> Bench:
    """`four_port` plus the measured STM32G030C8 on port 3, known by its UID as `g030-a`."""
    world.stm32g0(SEL.format(3), G030_UID)
    four_port.add_board("g030-a", "STM32G030C8", at=("swd4", 3), device_id="003600704e32500620373830")
    return four_port


def test_verifies_stm32g0_by_uid(g0: Bench, world: World) -> None:
    report = scan(g0, ["swd4.3"])
    assert outcomes(report) == {"swd4.3": "verified"}
    assert report.ports[0].message == "g030-a, device ID 003600704e32500620373830"
    assert [c for c in world.calls() if not c.startswith("list")] == [f"dap {SEL.format(3)}"]
    board = g0.inventory.board("g030-a")
    assert (board.dpidr, board.device_code, board.flash_kb) == (0x0BC11477, 0x466, 64)


def test_moves_stm32g0_by_uid(g0: Bench, world: World) -> None:
    world.remove(SEL.format(3))
    world.stm32g0(SEL.format(2), G030_UID)
    report = scan(g0)
    assert outcomes(report)["swd4.2"] == "moved"
    assert "moved g030-a here from swd4.3" in report.ports[2].message
    assert g0.inventory.board("g030-a").placement.port == 2  # type: ignore[union-attr]
    assert outcomes(report)["swd4.3"] == "empty"


def test_new_stm32g0_is_described(g0: Bench, world: World) -> None:
    world.stm32g0(SEL.format(2), [0x1, 0x2, 0x3])
    report = scan(g0, ["swd4.2"])
    assert outcomes(report) == {"swd4.2": "identify"}
    assert report.ports[0].message == (
        "unknown board: STMicroelectronics STM32G03x/G04x, Cortex-M0+, 64 KB flash, 48 pins, "
        "device ID 000000010000000200000003; could be STM32G030C8, STM32G031C8, STM32G041C8"
    )
    found = report.ports[0].found
    assert found is not None and found.suggested_name == "stm32g030-1"


def test_locked_stm32g0_keeps_recorded_board(g0: Bench, world: World) -> None:
    world.stm32g0(SEL.format(3), None)
    report = scan(g0, ["swd4.3"])
    assert outcomes(report) == {"swd4.3": "unverified"}
    assert report.ports[0].message == "g030-a, unverified (device ID unreadable)"
    assert report.ports[0].locked is None  # its AP reaches the system: only the UID reads fault


@pytest.mark.parametrize(
    "model",
    [{"device_code": 0x460}, {"dpidr": 0x0BC12477}],
    ids=["another-line", "another-dpidr"],
)
def test_another_stm32g0_isnt_the_recorded_one(g0: Bench, world: World, model: dict[str, int]) -> None:
    """An STM32G0 with no readable UID, on the port of a G0 board recorded with another device code or DPIDR."""
    scan(g0, ["swd4.3"])  # records the G030's device code and DPIDR
    world.stm32g0(SEL.format(3), None, **model)
    report = scan(g0, ["swd4.3"])
    assert outcomes(report) == {"swd4.3": "identify"}
    assert "; g030-a is recorded here" in report.ports[0].message


def test_chip_list(world: World) -> None:
    names = ProbeRs().chip_list()
    assert names[:2] == ["nRF52805_xxAA", "nRF52810_xxAA"] and "STM32G030C8" in names
    assert not [n for n in names if n.endswith(":") or " " in n]


def test_stm32g0_candidates(g0: Bench, world: World) -> None:
    """Device code 0x466, 64 KB: package 7 (48 pins) leaves 3 names; a package code with no pin letter leaves 12."""
    names = ProbeRs().chip_list()
    world.stm32g0(SEL.format(2), [0x1, 0x2, 0x3])
    ident = scan(g0, ["swd4.2"]).ports[0].found.identity  # type: ignore[union-attr]
    assert chip_candidates(ident, names) == ("STM32G030C8", "STM32G031C8", "STM32G041C8")
    world.stm32g0(SEL.format(2), [0x1, 0x2, 0x3], package=3)
    report = scan(g0, ["swd4.2"])
    found = report.ports[0].found
    assert found is not None and len(found.candidates) == 12
    assert {c[:9] for c in found.candidates} == {"STM32G030", "STM32G031", "STM32G041"}
    assert all(c.endswith("8") for c in found.candidates)
    assert report.ports[0].message.endswith(
        "could be STM32G030C8, STM32G030K8, STM32G031C8, STM32G031F8, STM32G031G8, STM32G031K8 and 6 more"
    )


def test_chip_list_once_per_scan(g0: Bench, world: World) -> None:
    world.stm32g0(SEL.format(1), [0x1, 0x2, 0x3])
    world.stm32g0(SEL.format(2), [0x4, 0x5, 0x6])
    report = scan(g0)
    assert [r.outcome for r in report.ports] == ["verified", "identify", "identify", "verified"]
    assert world.calls().count("chip list") == 1
    world.remove(SEL.format(1))
    world.remove(SEL.format(2))
    scan(g0)
    assert world.calls().count("chip list") == 1  # nothing to identify: not listed


def test_unknown_device_code_has_no_candidates(four_port: Bench, world: World) -> None:
    world.target(SEL.format(2), "STM32", None, designer="STMicroelectronics", device_code=0x413)
    found = scan(four_port, ["swd4.2"]).ports[0].found
    assert found is not None and found.candidates == () and found.suggested_name == "board-1"
    assert "chip list" not in world.calls()


def test_suggest_name() -> None:
    assert suggest_name("STM32G031C8", ["stm32g031-1"]) == "stm32g031-2"
    assert suggest_name("nRF52833_xxAA", []) == "nrf52833-1"
    assert suggest_name("nRF54L15", ["nrf54l15-1", "nrf54l15-2"]) == "nrf54l15-3"
    assert suggest_name("STM32F407VG", []) == "stm32f407vg-1"  # no line known
    assert suggest_name(None, ["board-1"]) == "board-2"


def test_identify_offers_candidates_and_matching_boards(g0: Bench, world: World) -> None:
    """Identify gets the candidates, and only boards that could be the chip, the identified family's first."""
    scan(g0, ["swd4.3"])  # records g030-a's DPIDR and device code
    g0.inventory.add_board("spare54", "nRF54L15")
    g0.inventory.add_board("spare-g0", "STM32G031K8")
    g0.inventory.add_board("other-line", "STM32G071RB", device_code=0x460)
    world.stm32g0(SEL.format(2), [0x1, 0x2, 0x3])
    seen: list[Found] = []
    boards: list[list[str]] = []

    def identify(found: Found, candidates: list) -> NewBoard:  # type: ignore[type-arg]
        seen.append(found)
        boards.append([b.name for b in candidates])
        return NewBoard(found.suggested_name or "?", found.candidates[1])

    report = scan(g0, ["swd4.2"], identify=identify)
    assert boards == [["spare-g0", "spare54"]]
    assert seen[0].candidates == ("STM32G030C8", "STM32G031C8", "STM32G041C8")
    assert seen[0].suggested_name == "stm32g030-1"
    assert report.ports[0].outcome == "identified"
    board = g0.inventory.board("stm32g030-1")
    assert board.chip == "STM32G031C8" and board.device_code == 0x466 and board.flash_kb == 64
    assert board.dpidr == 0x0BC11477


# Only reading what's known to be there, and reporting failures as failures


def test_nordic_known_by_device_code(four_port: Bench, world: World) -> None:
    """An nRF52833 probe-rs can't detect is still an nRF52833 by its ROM table's part number, read directly."""
    world.target(SEL.format(2), "nRF52", [0x777, 0x1])
    report = scan(four_port, ["swd4.2"])
    assert report.ports[0].message.startswith("unknown board: nRF52833_xxAA, device ID 0000077700000001")
    assert not [c for c in world.calls() if c.startswith(("info", "read"))]  # no probe-rs attach


def test_other_nordic_found_by_vendor(four_port: Bench, world: World) -> None:
    """A Nordic chip whose part number probectl doesn't know (an nRF53 here) has its ID read as a Nordic family."""
    world.target(SEL.format(2), "nRF53", [0x535, 0x1])
    report = scan(four_port, ["swd4.2"])
    assert "device ID 0000053500000001" in report.ports[0].message


def test_unknown_vendor_isnt_read_as_nordic(four_port: Bench, world: World) -> None:
    """A Cortex-M3 with only Arm's ROM table, and RAM where an nRF52 has its device ID, isn't taken for an nRF52."""
    scan(four_port)  # records dk52-a's DPIDR
    world.target(SEL.format(0), "other", [0xDEADBEEF, 0x12345678])
    world.target(SEL.format(2), "other", [0xDEADBEEF, 0x12345678])
    report = scan(four_port, ["swd4.0", "swd4.2"])
    assert outcomes(report) == {"swd4.0": "identify", "swd4.2": "identify"}
    assert (
        report.ports[0].message
        == "unknown board: unknown chip, Cortex-M3, device ID unreadable; dk52-a (nrf52833dk) is recorded here"
    )
    assert report.ports[1].message == "unknown board: unknown chip, Cortex-M3, device ID unreadable"
    assert four_port.inventory.board_with_device_id("deadbeef12345678") is None


def test_probe_rs_path_never_reads_an_unidentified_chip(world: World, bench: Bench) -> None:
    """Through probe-rs, a chip it doesn't detect and whose vendor isn't named isn't read as an nRF, even where an
    nRF board is recorded."""
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    world.target("1366:0101:J1", "other", [0xDEADBEEF, 0x12345678], designer="ARM Ltd")
    bench.inventory.add_probe("jlink", "1366:0101:J1")
    bench.add_board("dk52-a", "nRF52833_xxAA", at=("jlink", 0), device_id="0000052a00000001")
    report = scan(bench)
    assert outcomes(report) == {"jlink.0": "unverified"}
    assert [c.split()[0] for c in world.calls() if not c.startswith("list")] == ["info", "info"]


def test_probe_rs_path_reads_a_nordic_chip_it_cant_detect(world: World, bench: Bench) -> None:
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    world.target("1366:0101:J1", "nRF52", [0x52A, 0x1])
    bench.inventory.add_probe("jlink", "1366:0101:J1")
    bench.add_board("dk52-a", "nRF52833_xxAA", at=("jlink", 0), device_id="0000052a00000001")
    assert outcomes(scan(bench)) == {"jlink.0": "verified"}
    assert "read --probe 1366:0101:J1 --chip nRF52833_xxAA b32 0x10000060 2" in world.calls()


def test_inaccessible_probe_is_an_error(four_port: Bench, world: World) -> None:
    """A probe this user can't open: every port is an error, never empty, and `--clear-empty` keeps its boards."""
    world.set_probe(SERIAL, inaccessible=True)
    report = scan(four_port, clear_empty=True)
    assert outcomes(report) == {f"swd4.{n}": "error" for n in range(4)}
    assert report.ports[0].message.startswith("no permission to open the probe: this user needs read-write access")
    assert report.ports[0].message.endswith("; dk52-a (nrf52833dk) is recorded here")
    assert [r.port for r in report.errors] == [f"swd4.{n}" for n in range(4)]
    assert four_port.inventory.board("dk52-a").placement is not None
    assert not [c for c in world.calls() if not c.startswith("list")]  # nothing tried


def test_direct_reads_without_permission(four_port: Bench, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """No permission on the USB device for direct reads (probe-rs not saying so in `list`): an error, not empty."""
    monkeypatch.setenv("FAKE_DAP_UNAVAILABLE", "no permission to open USB device 1209:0001:SER4: ...")
    world.set_probe(SERIAL, busy=True)  # probe-rs can't open it either
    report = scan(four_port, ["swd4.0", "swd4.2"], clear_empty=True)
    assert outcomes(report) == {"swd4.0": "error", "swd4.2": "error"}
    assert (
        report.warnings[0]
        == "swd4.0: no direct reads (no permission to open USB device 1209:0001:SER4: ...); used probe-rs"
    )
    assert report.ports[0].message.startswith("the probe is busy: another program has it open")
    assert four_port.inventory.board("dk52-a").placement is not None


@pytest.mark.parametrize("state", [{"busy": True}, {"inaccessible": True}])
def test_probe_rs_failure_keeps_the_recorded_board(world: World, bench: Bench, state: dict[str, bool]) -> None:
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    bench.inventory.add_probe("jlink", "1366:0101:J1")
    bench.add_board("dk52-a", "nRF52833_xxAA", at=("jlink", 0), device_id="0000052a00000001")
    world.set_probe("J1", **state)
    report = scan(bench, clear_empty=True)
    assert outcomes(report) == {"jlink.0": "error"}
    assert bench.inventory.board("dk52-a").placement is not None


def test_unrecognized_probe_rs_output_keeps_the_recorded_board(world: World, bench: Bench) -> None:
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    world.target("1366:0101:J1", "nRF52", [0x52A, 0x1], info_error="Error: Something new went wrong.")
    bench.inventory.add_probe("jlink", "1366:0101:J1")
    bench.add_board("dk52-a", "nRF52833_xxAA", at=("jlink", 0), device_id="0000052a00000001")
    report = scan(bench, clear_empty=True)
    assert outcomes(report) == {"jlink.0": "error"}
    assert "unrecognized output: Error: Something new went wrong." in report.ports[0].message
    assert bench.inventory.board("dk52-a").placement is not None


def test_nothing_answering_through_probe_rs_is_still_empty(world: World, bench: Bench) -> None:
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    bench.inventory.add_probe("jlink", "1366:0101:J1")
    bench.add_board("dk52-a", "nRF52833_xxAA", at=("jlink", 0), device_id="0000052a00000001")
    assert outcomes(scan(bench)) == {"jlink.0": "no-answer"}
    assert outcomes(scan(bench, clear_empty=True)) == {"jlink.0": "cleared"}


def test_probe_rs_timeout_ends_only_that_port(four_port: Bench, world: World) -> None:
    world.probe("J1", None, vid="1366", pid="0101", kind="J-Link")
    world.target("1366:0101:J1", "nRF52", [0x52A, 0x1], hang=True)
    four_port.inventory.add_probe("jlink", "1366:0101:J1")
    four_port.probe_rs = ProbeRs(timeout=0.5)
    report = scan(four_port)
    jlink = next(r for r in report.ports if r.port == "jlink.0")
    assert jlink.outcome == "error" and jlink.message == "probe-rs info timed out after 0.5s"
    assert outcomes(report)["swd4.1"] == "verified"


def test_adding_a_probe_under_a_taken_name_is_a_warning(four_port: Bench, world: World) -> None:
    world.probe("NEW1", [0, 1])
    report = scan(four_port, add_probe=lambda base, entries: ("swd4", False))
    assert report.warnings == ["didn't add probe 1209:0001:NEW1: probe swd4 already exists"]
    assert list(report.unknown) == ["1209:0001:NEW1"]


RPI = "Raspberry Pi Trading Ltd"
#: A Pico's flash ID (measured on a W25Q16JV), as the fake's two words and as scan records it.
PICO_FLASH = [0x50031519, 0x08968F1C]
PICO_ID = "5003151908968f1c"
REBOOTED = "; rebooted to read its flash ID"


@pytest.fixture(autouse=True)
def short_rp2040_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp2040, "CALL_TIMEOUT", 0.02)
    monkeypatch.setattr(rp2040, "REBOOT_SETTLE", 0)


def rp2040_events(world: World) -> list[str]:
    return [c.split()[1] for c in world.calls() if c.startswith("rp2040 ")]


@pytest.fixture
def pico(four_port: Bench, world: World) -> Bench:
    """`four_port` plus a Pico on port 2, recorded there as `rp2040-1` with its flash ID."""
    world.target(SEL.format(2), "RP2040", PICO_FLASH, designer=RPI)
    four_port.add_board("rp2040-1", "RP2040", at=("swd4", 2), device_id=PICO_ID)
    return four_port


def test_rp2040_is_verified_by_its_flash_id(pico: Bench, world: World) -> None:
    """A recorded RP2040 board is verified by its flash ID, in one direct attach that resets the chip and reboots it,
    and the port's result says so."""
    report = scan(pico, ["swd4.2"])
    assert outcomes(report) == {"swd4.2": "verified"}
    assert report.ports[0].message == f"rp2040-1, device ID {PICO_ID}{REBOOTED}"
    assert report.ports[0].rebooted and not report.warnings
    assert [c for c in world.calls() if c.startswith("dap")] == [f"dap {SEL.format(2)}"]
    assert rp2040_events(world) == ["rescue-reset", "reboot"]


def test_moved_rp2040_is_found_again(pico: Bench, world: World) -> None:
    world.remove(SEL.format(2))
    world.target(SEL.format(3), "RP2040", PICO_FLASH, designer=RPI)
    report = scan(pico, ["swd4.2", "swd4.3"])
    assert outcomes(report) == {"swd4.2": "empty", "swd4.3": "moved"}
    assert report.ports[1].message == f"moved rp2040-1 here from swd4.2{REBOOTED}"
    placement = pico.inventory.board("rp2040-1").placement
    assert placement is not None and placement.port == 3


def test_rp2040_boards_are_told_apart(pico: Bench, world: World) -> None:
    """A second RP2040 with another flash ID isn't the recorded board: it goes to identify, which records its ID."""
    world.target(SEL.format(3), "RP2040", [0xE6614C31, 0x1B2A4C2D], designer=RPI)
    report = scan(pico, ["swd4.3"], dry_run=True)
    assert outcomes(report) == {"swd4.3": "identify"}
    assert report.ports[0].message == f"unknown board: RP2040, device ID e6614c311b2a4c2d; could be RP2040{REBOOTED}"

    def identify(found: Found, candidates: object) -> NewBoard:
        return NewBoard(found.suggested_name or "?", found.chip or "?")

    assert outcomes(scan(pico, ["swd4.3"], identify=identify)) == {"swd4.3": "identified"}
    assert pico.inventory.board("rp2040-2").device_id == "e6614c311b2a4c2d"
    assert outcomes(scan(pico, ["swd4.2", "swd4.3"])) == {"swd4.2": "verified", "swd4.3": "verified"}


@pytest.mark.parametrize(
    ("flash", "model"),
    [(None, {}), (PICO_FLASH, {"hang": "EX"}), (PICO_FLASH, {"later_ids": [[0x50031519, 0x08968F1D]]})],
    ids=["ff", "hang", "disagree"],
)
def test_unreadable_rp2040_id(pico: Bench, world: World, flash: list[int] | None, model: dict[str, object]) -> None:
    """A flash without `0x4B`, a bootrom routine that never returns and two reads that disagree all give no device
    ID, so the board is unverified, and the chip is still rebooted."""
    world.target(SEL.format(2), "RP2040", flash, designer=RPI, **model)
    report = scan(pico, ["swd4.2"])
    assert outcomes(report) == {"swd4.2": "unverified"}
    assert report.ports[0].message == f"rp2040-1, unverified (device ID unreadable){REBOOTED}"
    assert rp2040_events(world) == ["rescue-reset", "reboot"]


def test_rp2040_held_after_a_failed_reboot_is_a_warning(pico: Bench, world: World) -> None:
    world.target(SEL.format(2), "RP2040", PICO_FLASH, designer=RPI, watchdog=False)
    report = scan(pico, ["swd4.2"])
    assert outcomes(report) == {"swd4.2": "verified"}
    assert report.warnings == [
        "swd4.2: the RP2040 may be held in its bootrom; power-cycle it (the watchdog didn't reset the chip)"
    ]


def test_dry_run_reads_and_reboots_an_rp2040(pico: Bench, world: World) -> None:
    report = scan(pico, ["swd4.2"], dry_run=True)
    assert outcomes(report) == {"swd4.2": "verified"} and report.ports[0].rebooted
    assert rp2040_events(world) == ["rescue-reset", "reboot"]


def test_clear_empty_leaves_an_rp2040_alone(pico: Bench, world: World) -> None:
    report = scan(pico, ["swd4.2"], clear_empty=True)
    assert outcomes(report) == {"swd4.2": "verified"}
    placement = pico.inventory.board("rp2040-1").placement
    assert placement is not None and placement.port == 2


def test_rp2040_recorded_without_an_id_goes_to_identify(four_port: Bench, world: World) -> None:
    """A board recorded with no device ID, once its ID can be read, goes to identify, which offers it first; answering
    with it records the ID."""
    world.target(SEL.format(2), "RP2040", PICO_FLASH, designer=RPI)
    four_port.add_board("rp2040-1", "RP2040", at=("swd4", 2), dpidr=0x0BC12477)
    report = scan(four_port, ["swd4.2"])
    assert outcomes(report) == {"swd4.2": "identify"}
    assert report.ports[0].message.endswith(f"; rp2040-1 is recorded here{REBOOTED}")
    offered: list[list[str]] = []

    def identify(found: Found, candidates: list) -> ExistingBoard:  # type: ignore[type-arg]
        offered.append([b.name for b in candidates])
        return ExistingBoard(candidates[0].name)

    assert outcomes(scan(four_port, ["swd4.2"], identify=identify)) == {"swd4.2": "identified"}
    assert offered[0][0] == "rp2040-1"
    assert four_port.inventory.board("rp2040-1").device_id == PICO_ID


def test_new_rp2040_is_identified(four_port: Bench, world: World) -> None:
    """An unrecorded RP2040 goes to identify as one, and once added with its flash ID is verified on later scans."""
    world.target(SEL.format(2), "RP2040", PICO_FLASH, designer=RPI)
    report = scan(four_port, ["swd4.2"], dry_run=True)
    assert outcomes(report) == {"swd4.2": "identify"}
    assert report.ports[0].message == f"unknown board: RP2040, device ID {PICO_ID}; could be RP2040{REBOOTED}"
    found = report.ports[0].found
    assert found is not None and found.candidates == ("RP2040",) and found.chip == "RP2040"
    assert found.suggested_name == "rp2040-1"
    assert (found.identity.vendor, found.identity.device_code, found.identity.family) == (RPI, 0x1002, "RP2040")

    def identify(found: Found, candidates: object) -> NewBoard:
        return NewBoard(found.suggested_name or "?", found.chip or "?")

    assert outcomes(scan(four_port, ["swd4.2"], identify=identify)) == {"swd4.2": "identified"}
    board = four_port.inventory.board("rp2040-1")
    assert (board.chip, board.dpidr, board.device_code, board.device_id) == ("RP2040", 0x0BC12477, 0x1002, PICO_ID)
    assert outcomes(scan(four_port, ["swd4.2"])) == {"swd4.2": "verified"}


def test_rp2040_isnt_the_recorded_nrf52(four_port: Bench, world: World) -> None:
    """An RP2040 where an nRF52833 is recorded: its TARGETID rules that board out."""
    world.target(SEL.format(0), "RP2040", PICO_FLASH, designer=RPI)
    report = scan(four_port, ["swd4.0"])
    assert outcomes(report) == {"swd4.0": "identify"}
    assert report.ports[0].message.endswith(f"could be RP2040; dk52-a (nrf52833dk) is recorded here{REBOOTED}")


def test_other_chips_are_never_written_to(g0: Bench, world: World) -> None:
    """Scanning nRF and STM32 targets writes nothing to them (the fake fails the scan on any memory write) and
    reboots nothing."""
    report = scan(g0)
    assert {r.outcome for r in report.ports if r.port.startswith("swd4")} == {"verified", "empty"}
    assert not any(r.rebooted for r in report.ports)
    assert rp2040_events(world) == []


def test_progress_sees_each_port_once(four_port: Bench, world: World) -> None:
    """`progress` gets each port's result once, as it's done, held ports included."""
    other = Locks()
    other.acquire(["port/swd4.1"], {"pid": 99})
    seen: list[PortResult] = []
    report = scan(four_port, progress=seen.append)
    other.release()
    assert [(r.port, r.outcome) for r in seen] == [
        ("swd4.0", "verified"),
        ("swd4.1", "held"),
        ("swd4.2", "empty"),
        ("swd4.3", "empty"),
    ]
    assert [r.port for r in report.ports] == [r.port for r in seen]


def test_board_candidates_are_what_identify_offers(g0: Bench, world: World) -> None:
    """`board_candidates` gives a target's existing boards in the order identify offers them: the board recorded on
    the port first, then the family read."""
    scan(g0, ["swd4.3"])
    g0.inventory.add_board("spare-g0", "STM32G031K8")
    g0.inventory.add_board("other-line", "STM32G071RB", device_code=0x460)
    g0.add_board("spare54", "nRF54L15", at=("swd4", 2))
    world.stm32g0(SEL.format(2), [0x1, 0x2, 0x3])
    offered: list[list[str]] = []

    def identify(found: Found, candidates: list) -> None:  # type: ignore[type-arg]
        offered.append([b.name for b in candidates])

    scan(g0, ["swd4.2"], identify=identify)
    found = scan(g0, ["swd4.2"]).ports[0].found
    assert found is not None
    assert [b.name for b in board_candidates(g0, found)] == offered[0] == ["spare54", "spare-g0"]
