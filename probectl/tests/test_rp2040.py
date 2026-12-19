"""Tests for `rp2040`: reading an RP2040 board's flash unique ID, and the reboot that always follows, against
`fake_dap`'s RP2040."""

from __future__ import annotations

from typing import Any

import pytest

from fake_dap import FakeLink, Rp2040, model
from probectl import rp2040
from probectl.chips import MULTIDROP
from probectl.dap import Dap, DapError
from probectl.rp2040 import FlashRead, read_flash_id

FLASH_ID = [0x50031519, 0x08968F1C]


def read(**target: Any) -> tuple[FlashRead, FakeLink, Rp2040]:
    link = FakeLink(model({"family": "RP2040", "device_id": FLASH_ID, **target}))
    assert link.model is not None and link.model.chip is not None
    d = Dap(link)
    d.attach()
    return read_flash_id(d, MULTIDROP[0]), link, link.model.chip


@pytest.fixture(autouse=True)
def short_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rp2040, "CALL_TIMEOUT", 0.02)
    monkeypatch.setattr(rp2040, "RX_TIMEOUT", 0.02)
    monkeypatch.setattr(rp2040, "REBOOT_SETTLE", 0)


def test_reads_the_flash_id_and_reboots() -> None:
    """The ID is the flash's 8 bytes in the order it sends them; the chip is reset first, and rebooted after into its
    firmware by the watchdog, with halting debug off and the bootrom given no PC to jump to."""
    result, link, chip = read()
    assert result == FlashRead("5003151908968f1c")
    assert link.rescue_resets == 1 and chip.commands == 2
    assert chip.state == "firmware" and chip.debugen_at_reboot is False
    assert (chip.scratch4, chip.wdsel) == (0, 0x1FFFC)


def test_flash_without_read_unique_id() -> None:
    """A flash that answers `FF` to `0x4B` gives no ID, never an all-ones one, and the chip is still rebooted."""
    result, _, chip = read(device_id=None)
    assert result == FlashRead(None)
    assert chip.state == "firmware"


def test_disagreeing_reads_give_no_id() -> None:
    result, _, chip = read(later_ids=[[0x50031519, 0x08968F1D]])
    assert result == FlashRead(None)
    assert chip.commands == 2 and chip.state == "firmware"


@pytest.mark.parametrize("routine", ["IF", "EX"])
def test_a_routine_that_never_returns(routine: str) -> None:
    """A bootrom routine that doesn't return to the `bkpt` in time: no ID, no command sent, and still a reboot."""
    result, _, chip = read(hang=routine)
    assert result == FlashRead(None)
    assert chip.commands == 0 and chip.state == "firmware"


def test_the_reboot_runs_when_the_read_fails_early() -> None:
    """A bootrom without the magic word stops the read before any routine runs; the reboot still runs."""
    link = FakeLink(model({"family": "RP2040", "device_id": FLASH_ID}))
    assert link.model is not None and link.model.chip is not None
    link.model.memory[0x10] = 0
    d = Dap(link)
    d.attach()
    assert read_flash_id(d, MULTIDROP[0]) == FlashRead(None)
    assert link.model.chip.commands == 0 and link.model.chip.state == "firmware"


def test_a_reboot_that_doesnt_happen_is_reported() -> None:
    """If the chip wasn't reset by the watchdog, the read says why, as it may be left in its bootrom."""
    result, _, chip = read(watchdog=False)
    assert result == FlashRead("5003151908968f1c", "the watchdog didn't reset the chip")
    assert chip.state == "stuck"


def test_a_failed_read_doesnt_hide_a_missing_reboot(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rescue reset's own `S_RESET_ST` doesn't pass for the watchdog's: a read that fails before DHCSR is read,
    followed by a watchdog that doesn't fire, is still reported."""

    def fails(d: Dap, timeout: float) -> None:
        raise DapError("halt failed")

    monkeypatch.setattr(Dap, "halt", fails)
    result, _, chip = read(watchdog=False)
    assert result == FlashRead(None, "the watchdog didn't reset the chip")
    assert chip.state == "bootrom"
