"""Tests for `dap`: CMSIS-DAP transfers, SELECT and fault handling, and the ROM-table walk, against `fake_dap`'s
model targets."""

from __future__ import annotations

import errno

import pytest

from fake_dap import LOCKED_NRF52_AP, RP2040_DPIDR, RP2040_TARGETID, FakeLink, model
from probectl.chips import core_name, vendor_name
from probectl.dap import Dap, DapError, DapUnavailable, Locked, NoTarget, UsbLink, probe_target

G030_UID = [0x00360070, 0x4E325006, 0x20373830]


def attached(target: dict[str, object] | None, packet_size: int = 64) -> tuple[Dap, FakeLink]:
    link = FakeLink(model(target) if target is not None else None, packet_size)
    d = Dap(link)
    d.attach()
    return d, link


def g030() -> dict[str, object]:
    return {"family": "STM32G0", "device_id": G030_UID}


def test_attach_reads_the_dpidr_and_powers_up() -> None:
    d, link = attached(g030())
    assert d.dpidr == 0x0BC11477
    assert link.ctrl == 0x50000000
    assert d.packet_size == 64


def test_attach_resets_a_stale_dp_bank() -> None:
    """A DPBANKSEL left non-zero by an earlier session would bank CTRL/STAT out: attach zeroes SELECT first."""
    link = FakeLink(model(g030()), select=0x2)
    d = Dap(link)
    d.attach()
    assert link.select == 0 and link.ctrl == 0x50000000
    assert d.read_words(0x1FFF7590, 3) == G030_UID


def test_nothing_answers() -> None:
    """A port where nothing answers is tried as each multidrop chip before it's taken as empty."""
    link = FakeLink(None)
    with pytest.raises(NoTarget):
        Dap(link).attach()
    assert link.targetsels == [RP2040_TARGETID]


def rp2040() -> dict[str, object]:
    return {"family": "RP2040", "device_id": None}


def test_attach_selects_rp2040_core_0() -> None:
    """On an RP2040, where a plain line reset reaches only the Rescue DP, attach selects core 0's DP and reads its
    DPIDR and TARGETID."""
    d, link = attached(rp2040())
    assert (d.dpidr, d.targetid) == (RP2040_DPIDR, RP2040_TARGETID)
    assert d.multidrop is not None and d.multidrop.name == "RP2040"
    assert link.targetsels == [0x01002927] and link.ctrl == 0x50000000


def test_rescue_dp_is_never_powered_up() -> None:
    """A power-up request to the RP2040's Rescue DP resets the chip: attach, the identification reads and close never
    send it one."""
    d, link = attached(rp2040())
    probed = probe_target(d)
    d.close()
    assert link.rescue_resets == 0
    assert probed.vendor_table is None and probed.designers == ("Raspberry Pi Trading Ltd",)
    assert probed.targetid == RP2040_TARGETID
    assert probed.cpuid is not None and core_name(probed.cpuid) == "Cortex-M0+"


def test_rp2040_without_its_rescue_dp() -> None:
    """With no DP selected on a woken bus, nothing answers a plain line reset, and attach still selects core 0."""
    link = FakeLink(model(rp2040()))
    link.bus = "woken"
    d = Dap(link)
    assert d.attach() == RP2040_DPIDR
    assert link.rescue_resets == 0 and link.ctrl == 0x50000000


def test_selected_dp_must_be_the_one_asked_for() -> None:
    """A DP that answers the TARGETSEL with another TARGETID isn't powered up: attach raises."""
    link = FakeLink(model(rp2040()))
    assert link.model is not None
    link.model.targetid = 0x02002927
    with pytest.raises(DapError, match="selected a debug port with TARGETID 0x02002927"):
        Dap(link).attach()
    assert link.ctrl == 0 and link.rescue_resets == 0


def test_dpv2_target_attaches_without_targetsel() -> None:
    """A DPv2 target whose TARGETID isn't a multidrop chip's attaches through the DP that answered, and its TARGETID
    is kept."""
    link = FakeLink(model({"family": "nRF54L", "device_id": [0x54A, 0x1]}))
    assert link.model is not None
    link.model.targetid = 0x00001289  # Nordic's designer code
    d = Dap(link)
    assert d.attach() == 0x6BA02477
    assert d.targetid == 0x00001289 and d.multidrop is None
    assert link.targetsels == [] and link.ctrl == 0x50000000


def test_read_words_and_select_caching() -> None:
    d, link = attached(g030())
    assert d.read_words(0x1FFF7590, 3) == G030_UID
    before = len(link.commands)
    assert d.read_at([0x1FFF75E0])[0] & 0xFFFF == 64
    # One packet, and SELECT isn't written again for the same AP bank.
    assert len(link.commands) == before + 1
    assert 0x08 not in link.commands[-1][3:4]


def test_transfers_split_to_the_packet_size() -> None:
    d, link = attached(g030(), packet_size=32)
    words = d.read_words(0xF0000FD0, 12)
    assert len(words) == 12
    assert len(link.commands) > 7  # more than the attach plus one transfer packet


def test_fault_clears_sticky_errors_and_raises() -> None:
    d, link = attached({"family": "STM32G0", "device_id": None})
    with pytest.raises(DapError, match="FAULT"):
        d.read_words(0x1FFF7590, 3)
    assert not link.sticky  # ABORT cleared it
    assert d.read_at([0x1FFF75E0])[0] & 0xFFFF == 64  # and reads work again


def test_probe_stm32g0() -> None:
    d, _ = attached(g030())
    probed = probe_target(d)
    assert (probed.ap_idr, probed.base) == (0x04770031, 0xF0000003)
    assert [(t.base, t.vendor, t.part) for t in probed.rom_tables] == [
        (0xF0000000, "STMicroelectronics", 0x466),
        (0xE00FF000, "ARM Ltd", 0x4C0),
    ]
    assert probed.vendor_table is not None and probed.vendor_table.part == 0x466
    assert probed.designers == ("STMicroelectronics",)
    assert probed.cpuid is not None and core_name(probed.cpuid) == "Cortex-M0+"


def test_probe_nrf54l() -> None:
    """The nRF54L15's AP BASE lacks its present bit, and the walk still finds its tables, as measured."""
    d, _ = attached({"family": "nRF54L", "device_id": [0x54A, 1]})
    probed = probe_target(d)
    assert d.dpidr == 0x6BA02477
    assert [(t.vendor, t.part) for t in probed.rom_tables] == [("Nordic VLSI ASA", 0x01C), ("ARM Ltd", 0x4C9)]
    assert probed.cpuid is not None and core_name(probed.cpuid) == "Cortex-M33"


def test_probe_locked_chip_names_no_vendor() -> None:
    d, _ = attached({"family": "nRF52", "device_id": None})
    probed = probe_target(d)
    assert probed.rom_tables == () and probed.vendor_table is None and probed.cpuid is None


def test_locked_nrf52_reads_fail() -> None:
    """A locked nRF52's disabled AP acknowledges every read with 0x23000000: memory reads refuse it, rather than
    returning that as memory contents."""
    d, _ = attached({"family": "nRF52", "device_id": None})
    assert d.ap_read(0, 0xFC) == LOCKED_NRF52_AP
    assert d.transfer([(0x0F, None)]) == [LOCKED_NRF52_AP]  # DRW too
    with pytest.raises(DapError, match=r"AP 0 isn't a MEM-AP \(IDR 0x23000000\)"):
        d.read_words(0x10000060, 2)


def test_reads_need_device_access() -> None:
    """A MEM-AP whose CSW.DeviceEn is clear can't reach the system: memory reads refuse it."""
    link = FakeLink(model(g030()))
    assert link.model is not None
    link.model.device_en = False
    d = Dap(link)
    d.attach()
    with pytest.raises(DapError, match="no access to the system"):
        d.read_words(0x1FFF7590, 3)


def test_locked_nrf54l_reads_fail() -> None:
    d, _ = attached({"family": "nRF54L", "device_id": None})
    with pytest.raises(Locked, match="no access to the system"):
        d.read_words(0x00FFC304, 2)


def test_probe_locked_nrf54l_reads_its_ctrl_ap() -> None:
    """A locked nRF54L: no ROM tables or CPUID, but its CTRL-AP says it's protected, and gives its part number."""
    d, _ = attached({"family": "nRF54L", "device_id": None})
    probed = probe_target(d)
    assert probed.rom_tables == () and probed.cpuid is None
    assert probed.locked is not None and probed.locked.startswith("AP 0 has no access to the system")
    assert probed.ctrl_ap is not None and probed.ctrl_ap.protected and probed.ctrl_ap.part == 0x01C
    assert probed.designers == ("Nordic VLSI ASA",)


def test_probe_unlocked_chip_skips_ctrl_ap() -> None:
    d, _ = attached({"family": "nRF54L", "device_id": [0x54A, 0x1]})
    probed = probe_target(d)
    assert probed.locked is None and probed.ctrl_ap is None and probed.vendor_table is not None


def test_probe_locked_chip_without_ctrl_ap() -> None:
    """A locked nRF52 has no CTRL-AP probectl knows: only why AP 0 can't read memory."""
    d, _ = attached({"family": "nRF52", "device_id": None})
    probed = probe_target(d)
    assert probed.locked == "AP 0 isn't a MEM-AP (IDR 0x23000000)" and probed.ctrl_ap is None


def test_mem_ap_checked_once_per_attach() -> None:
    d, link = attached(g030())
    d.read_words(0x1FFF7590, 3)
    before = len(link.commands)
    d.read_words(0x1FFF7590, 3)
    assert len(link.commands) == before + 1
    d.attach()
    before = len(link.commands)
    assert d.read_words(0x1FFF7590, 3) == G030_UID
    assert len(link.commands) > before + 1  # checked again


def test_close_powers_down_and_disconnects() -> None:
    """Close withdraws the power-up request, leaving the debug domain as attach found it."""
    d, link = attached(g030())
    d.close()
    assert link.ctrl == 0
    assert link.closed and link.commands[-1] == bytes([0x03])


def test_close_without_attach_only_disconnects() -> None:
    link = FakeLink(model(g030()))
    Dap(link).close()
    assert link.closed and link.commands == [bytes([0x03])]


def test_close_after_a_failed_connect() -> None:
    link = FakeLink(model(g030()), connect_fails=True)
    d = Dap(link)
    with pytest.raises(DapError, match="can't connect"):
        d.attach()
    assert d.dpidr is None
    d.close()
    assert link.closed and link.commands[-1] == bytes([0x03])


def test_vendor_names() -> None:
    assert vendor_name((0, 0x20)) == "STMicroelectronics"
    assert vendor_name((7, 0x01)) == "JEP106 7:0x01"
    assert core_name(0x410FC241) == "Cortex-M4"
    assert core_name(0x00000000) is None


class _Device:
    """Enough of a pyusb device for `UsbLink` to look at its serial number."""

    iSerialNumber = 3


def test_usb_permission_denied_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """A device whose serial can't be read for lack of permission: say so, not "no USB device"."""
    import usb.core
    import usb.util

    def denied(*args: object, **kwargs: object) -> str:
        raise usb.core.USBError("Access denied (insufficient permissions)", errno=errno.EACCES)

    monkeypatch.setattr(usb.core, "find", lambda **kwargs: [_Device()])
    monkeypatch.setattr(usb.util, "get_string", denied)
    with pytest.raises(DapUnavailable, match=r"^no permission to open USB device 1209:0001:S1: this user needs"):
        UsbLink("1209:0001-0:S1")
    monkeypatch.setattr(usb.util, "get_string", lambda *args: "other")
    with pytest.raises(DapUnavailable, match=r"^no USB device 1209:0001:S1$"):
        UsbLink("1209:0001-0:S1")
