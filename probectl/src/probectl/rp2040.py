"""Reading an RP2040 board's unique ID: its QSPI flash chip's 64-bit unique ID (the flash's `0x4B` command), which is
what pico-sdk's `pico_unique_board_id` returns.

The flash can't take a command while the chip runs from it, so the read resets the whole chip through its Rescue DP,
which leaves both cores parked in the bootrom and every peripheral reset. It then calls the bootrom's
`connect_internal_flash` and `flash_exit_xip` through the debugger, sends the command through the flash interface
(SSI) with chip select held low, and reboots the chip through the watchdog, so its firmware starts again from a clean
boot. Register addresses and values are the RP2040 datasheet's.
"""

from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass

from probectl.chips import Multidrop
from probectl.dap import DHCSR, REG_LR, REG_PC, REG_SP, REG_XPSR, S_HALT, S_RESET_ST, Dap, DapError
from probectl.probe_rs import device_id_from_words

#: The bootrom's magic word ('M', 'u', version 1) and the halfword pointer to its function table.
BOOTROM_MAGIC_ADDRESS = 0x10
BOOTROM_MAGIC = 0x01754D
BOOTROM_FUNC_TABLE = 0x14
#: The function table's codes (`MAKE_TAG`: the second letter in the high byte) of the two routines the read calls.
CONNECT_INTERNAL_FLASH = ord("F") << 8 | ord("I")
FLASH_EXIT_XIP = ord("X") << 8 | ord("E")

#: A `bkpt` instruction at the start of SRAM, where the routines return to, and the stack they run on.
SRAM = 0x20000000
BKPT = 0x0000BE00
STACK_TOP = SRAM + 0x1000
#: xPSR with only the Thumb bit set.
XPSR_THUMB = 0x01000000

#: The SSI's receive FIFO level and data registers.
SSI_RXFLR = 0x18000024
SSI_DR0 = 0x18000060
#: IO_QSPI's chip select control, and its OUTOVER field (bits 9:8) driving chip select low or high.
QSPI_SS_CTRL = 0x4001800C
CS_LOW = 2 << 8
CS_HIGH = 3 << 8
#: Read Unique ID: the command, 4 dummy bytes, then the 8-byte ID.
READ_UNIQUE_ID = 0x4B
DUMMY_BYTES = 4
ID_BYTES = 8

#: The watchdog's control register, its TRIGGER bit, and scratch register 4, where the bootrom finds a PC to jump to.
WATCHDOG_CTRL = 0x40058000
WATCHDOG_TRIGGER = 1 << 31
WATCHDOG_SCRATCH4 = 0x4005801C
#: PSM.WDSEL, and every block but the ring and crystal oscillators: what a watchdog reset resets.
PSM_WDSEL = 0x40010008
WDSEL_ALL_BUT_OSCILLATORS = 0x1FFFC

#: How long the parked core may take to halt.
HALT_TIMEOUT = 0.1
#: How long a bootrom routine may take to return: ≥100 ms; the two the read calls need a few ms.
CALL_TIMEOUT = 0.25
#: How long the flash may take to answer the command.
RX_TIMEOUT = 0.1
#: How long to give the watchdog reset before checking it happened.
REBOOT_SETTLE = 0.01


@dataclass(frozen=True)
class FlashRead:
    """What reading an RP2040 board's flash ID gave. The chip was reset and rebooted, whether or not the ID was
    read."""

    #: The flash's unique ID as hex, or None if it couldn't be read (or reads as all zeros or all ones).
    device_id: str | None
    #: Why the reboot may have left the chip in its bootrom, if it may have.
    reboot_error: str | None = None


def read_flash_id(d: Dap, chip: Multidrop) -> FlashRead:
    """Read the flash unique ID of the RP2040 on an attached `d`, whose selected debug port is `chip`'s core 0.

    Resets the chip first and always reboots it afterwards, whatever failed in between. The ID counts only if two
    reads of it agree.
    """
    device_id = None
    with contextlib.suppress(DapError):
        d.rescue_reset(chip)
        d.halt(HALT_TIMEOUT)
        device_id = _read_id(d)
    try:
        _reboot(d, chip)
    except DapError as e:
        return FlashRead(device_id, str(e))
    return FlashRead(device_id)


def _read_id(d: Dap) -> str | None:
    routines = _bootrom_functions(d)
    d.write_at([(SRAM, BKPT)])
    for code in (CONNECT_INTERNAL_FLASH, FLASH_EXIT_XIP):
        if code not in routines:
            raise DapError(f"the bootrom has no function {code:#06x}")
        _call(d, routines[code])
    first, second = _unique_id(d), _unique_id(d)
    if first != second:
        return None
    return device_id_from_words([int.from_bytes(first[:4], "big"), int.from_bytes(first[4:], "big")])


def _halfword(d: Dap, address: int) -> int:
    word = d.read_at([address & ~3])[0]
    return word >> 16 if address & 2 else word & 0xFFFF


def _bootrom_functions(d: Dap) -> dict[int, int]:
    """The bootrom's function table: each routine's address by its code."""
    magic = d.read_at([BOOTROM_MAGIC_ADDRESS])[0]
    if magic & 0xFFFFFF != BOOTROM_MAGIC:
        raise DapError(f"no RP2040 bootrom (magic {magic:#010x})")
    address = _halfword(d, BOOTROM_FUNC_TABLE)
    functions: dict[int, int] = {}
    while (code := _halfword(d, address)) != 0 and len(functions) < 64:
        functions[code] = _halfword(d, address + 2)
        address += 4
    return functions


def _call(d: Dap, routine: int) -> None:
    """Run the bootrom routine at `routine` on the halted core, returning to the `bkpt` at the start of SRAM."""
    d.write_core_register(REG_SP, STACK_TOP)
    d.write_core_register(REG_LR, SRAM | 1)
    d.write_core_register(REG_XPSR, XPSR_THUMB)
    d.write_core_register(REG_PC, routine & ~1)
    d.run()
    d.wait_halted(CALL_TIMEOUT)
    pc = d.read_core_register(REG_PC)
    if pc != SRAM:
        raise DapError(f"the bootrom routine at {routine:#06x} stopped at {pc:#010x}")


def _unique_id(d: Dap) -> bytes:
    """Send the flash Read Unique ID with chip select held low, and return the ID's bytes as the flash sends them."""
    length = 1 + DUMMY_BYTES + ID_BYTES
    d.write_at([(QSPI_SS_CTRL, CS_LOW)])
    try:
        d.write_at([(SSI_DR0, byte) for byte in [READ_UNIQUE_ID] + [0] * (length - 1)])
        deadline = time.monotonic() + RX_TIMEOUT
        while d.read_at([SSI_RXFLR])[0] < length:
            if time.monotonic() > deadline:
                raise DapError("the flash didn't answer Read Unique ID")
        received = d.read_at([SSI_DR0] * length)
    finally:
        d.write_at([(QSPI_SS_CTRL, CS_HIGH)])
    return bytes(b & 0xFF for b in received[1 + DUMMY_BYTES :])


def _reboot(d: Dap, chip: Multidrop) -> None:
    """Reset the whole chip through the watchdog, as at power-on, with core 0 free to run its firmware, then check
    that it was reset and isn't halted. Raises `DapError` if it may not have been."""
    d.select(chip)
    d.read_at([DHCSR])  # clears S_RESET_ST, which the rescue reset may have left set, so the check sees the watchdog's
    d.write_at([(WATCHDOG_SCRATCH4, 0), (PSM_WDSEL, WDSEL_ALL_BUT_OSCILLATORS)])
    d.end_debug()
    with contextlib.suppress(DapError):  # the chip resets under the write, which can go unacknowledged
        d.write_at([(WATCHDOG_CTRL, WATCHDOG_TRIGGER)])
    time.sleep(REBOOT_SETTLE)
    d.select(chip)
    dhcsr = d.read_at([DHCSR])[0]
    if not dhcsr & S_RESET_ST:
        raise DapError("the watchdog didn't reset the chip")
    if dhcsr & S_HALT:
        raise DapError("core 0 is halted after the reboot")
