"""A fake CMSIS-DAP link for tests: decodes the commands `probectl.dap` sends against a model target built from the
fake probe-rs's JSON world, so scan's direct reads run without hardware.

A world target (see `fake_probe_rs.py`) becomes a model with the DPIDR, AP, ROM tables, CPUID and memory measured
on the bench: an nRF52 or nRF54L (Nordic ROM table, FICR device ID), an STM32G0 (ST ROM table with its device code,
flash size, package and UID in system memory), another ST chip (`"family": "STM32"`, a device code and nothing
else), or another vendor's Cortex-M3 (`"family": "other"`, LPC17xx-like: only Arm's ROM table, and SRAM holding
`device_id` at `0x10000060`, where an nRF52's FICR has its device ID). `device_id` None locks it, as measured: an
nRF52's AP 0 is disabled and acknowledges every read with `0x23000000`, an nRF54L's clears CSW.DeviceEn and every
memory read faults, an ST chip's UID reads fault. An nRF54L also has Nordic's CTRL-AP (AP 2), locked or not, with its
APPROTECT status and part number. An RP2040 (`"family": "RP2040"`) is a multidrop target: a line reset alone reaches its
Rescue DP (as when it was selected last), which has no APs and counts each power-up request as a reset; after the
dormant wake-up, a line reset and a TARGETSEL for core 0, core 0's DP answers, with Arm's Cortex-M0+ ROM table.
Every open is logged to `$FAKE_PROBE_RS_LOG` as `dap <selector>`; `$FAKE_DAP_CONNECT_FAILS` makes every probe refuse
DAP_Connect, and an `"inaccessible"` probe can't be opened, as `UsbLink` says it.
"""

from __future__ import annotations

import json
import os
import struct
from collections.abc import Callable
from typing import Any

from probectl.dap import DapUnavailable, Link
from probectl.probe_rs import PERMISSION_HINT, Selector

#: FICR device-ID address of each Nordic family, as probectl's table has them.
FICR = {"nRF52": 0x10000060, "nRF54L": 0x00FFC304, "nRF53": 0x00FF0204, "nRF91": 0x00FF0204, "nRF51": 0x10000060}
#: Nordic ROM-table part numbers (measured: nRF52833 0x00D, nRF54L15 0x01C).
NORDIC_PARTS = {"nRF52": 0x00D, "nRF54L": 0x01C, "nRF53": 0x070, "nRF91": 0x090, "nRF51": 0x001}
ARM = (4, 0x3B)
NORDIC = (2, 0x44)
ST = (0, 0x20)
#: The RP2040's TARGETID, and its DPIDRs: core 0's, and the Rescue DP's.
RP2040_TARGETID = 0x01002927
RP2040_DPIDR = 0x0BC12477
RESCUE_DPIDR = 0x10212927
#: SWJ bits, as sent: JTAG-to-dormant, and the selection alert with the SWD activation code that wakes a dormant DP.
TO_DORMANT = format(0x33BBBBBA, "031b")[::-1]
#: A TARGETSEL write's request header (0x99), as sent.
TARGETSEL_REQUEST = format(0x99, "08b")[::-1]
WAKE_TO_SWD = format(0x19BC0EA2_E3DDAFE9_86852D95_6209F392, "0128b")[::-1] + "0000" + format(0x1A, "08b")[::-1]


#: What every AP 0 read returns on a locked nRF52 (measured on an nRF52833).
LOCKED_NRF52_AP = 0x23000000
#: The nRF54L's CTRL-AP: its number, IDR, and the APPROTECT status it reads locked (measured on nRF54L15).
CTRL_AP = 2
CTRL_AP_IDR = 0x32880000
CTRL_AP_LOCKED = 0x3


class Model:
    """A target's debug view: DP and AP 0 registers, other APs' registers and a memory map. Unmapped or locked
    reads FAULT."""

    def __init__(self, dpidr: int, ap_idr: int, base: int, cpuid: int | None) -> None:
        self.dpidr = dpidr
        self.ap_idr = ap_idr
        self.base = base
        self.memory: dict[int, int] = {}
        #: 4 KB pages that read as zero where `memory` has nothing (ROM tables).
        self.pages: set[int] = set()
        self.locked: set[tuple[int, int]] = set()
        #: CSW.DeviceEn, read back from AP 0's CSW.
        self.device_en = True
        #: Set: AP 0 is disabled, and every read of one of its registers acknowledges with this value.
        self.disabled_ap: int | None = None
        #: The registers of APs other than 0, by AP and address; any other reads as zero.
        self.aps: dict[int, dict[int, int]] = {}
        #: TARGETID (None: reads as zero) and DLPIDR, in DP banks 2 and 3.
        self.targetid: int | None = None
        self.dlpidr = 0
        #: Set on a multidrop target: the DP that answers a line reset without TARGETSEL, and the TARGETSEL bits 27:0
        #: that select a DP (instance 0, this one, or 0xF, `rescue`).
        self.rescue: Model | None = None
        self.multidrop_id: int | None = None
        if cpuid is not None:
            self.memory[0xE000ED00] = cpuid

    def component(self, base: int, jep106: tuple[int, int], part: int, cls: int, children: list[int]) -> None:
        """Add a CoreSight component (a ROM table if `cls` is 1, with entries pointing at `children`)."""
        cont, code = jep106
        self.pages.add(base)
        self.memory[base + 0xFD0] = cont
        self.memory[base + 0xFE0] = part & 0xFF
        self.memory[base + 0xFE4] = (part >> 8 & 0xF) | (code & 0xF) << 4
        self.memory[base + 0xFE8] = (code >> 4 & 0x7) | 0x8
        self.memory[base + 0xFF4] = cls << 4
        for i, child in enumerate(children):
            self.memory[base + 4 * i] = ((child - base) & 0xFFFFF000) | 3

    def words(self, address: int, values: list[int]) -> None:
        """Map `values` at `address`."""
        for i, v in enumerate(values):
            self.memory[address + 4 * i] = v & 0xFFFFFFFF

    def lock(self, start: int, end: int) -> None:
        """Make reads in [start, end) fault."""
        self.locked.add((start, end))

    def read(self, address: int) -> int | None:
        """The word at `address`, or None for a fault."""
        if any(a <= address < b for a, b in self.locked):
            return None
        if address in self.memory:
            return self.memory[address]
        if address & ~0xFFF in self.pages:
            return 0
        return None


def model(target: dict[str, Any]) -> Model:
    """Build the model for a world target."""
    family = target["family"]
    uid = target.get("device_id")
    if family in FICR:
        if family == "nRF54L":  # as measured on nRF54L15: DPv2, AHB5-AP, BASE without its present bit, Cortex-M33
            m = Model(target.get("dpidr", 0x6BA02477), 0x84770001, 0xE00FE002, 0x410FD214)
            m.component(0xE00FE000, NORDIC, NORDIC_PARTS[family], 1, [0xE00FF000])
            m.component(0xE00FF000, ARM, 0x4C9, 1, [0xE000E000])
        else:  # as measured on nRF52833: the Nordic table, then Arm's components
            m = Model(target.get("dpidr", 0x2BA01477), 0x24770011, 0xE00FF003, 0x410FC241)
            m.component(0xE00FF000, NORDIC, NORDIC_PARTS[family], 1, [0xE000E000])
        m.component(0xE000E000, ARM, 0x00C, 0xE, [])
        if family == "nRF54L":
            status = CTRL_AP_LOCKED if uid is None else 0
            m.aps[CTRL_AP] = {0xFC: CTRL_AP_IDR, 0x14: status, 0x30: NORDIC_PARTS[family]}
        if uid is None and family == "nRF54L":
            m.device_en = False
            m.lock(0, 1 << 32)
        elif uid is None:
            m.disabled_ap = LOCKED_NRF52_AP
        else:
            m.words(FICR[family], uid)
        return m
    if family == "RP2040":  # core 0's DP: an AHB-AP and Arm's Cortex-M0+ ROM table
        m = Model(target.get("dpidr", RP2040_DPIDR), 0x04770031, 0xE00FF003, 0x410CC601)
        m.component(0xE00FF000, ARM, 0x4C0, 1, [0xE000E000])
        m.component(0xE000E000, ARM, 0x008, 0xE, [])
        m.targetid, m.dlpidr, m.multidrop_id = RP2040_TARGETID, 0x00000001, RP2040_TARGETID
        m.rescue = Model(RESCUE_DPIDR, 0, 0, None)
        m.rescue.targetid, m.rescue.dlpidr = RP2040_TARGETID, 0xF0000001
        return m
    if family == "other":  # Arm's own ROM table and a Cortex-M3, with SRAM from 0x10000000
        m = Model(target.get("dpidr", 0x4BA00477), 0x24770011, 0xE00FF003, 0x412FC230)
        m.component(0xE00FF000, ARM, 0x4C3, 1, [0xE000E000])
        m.component(0xE000E000, ARM, 0x000, 0xE, [])
        m.words(0x10000060, uid or [0x12345678, 0x9ABCDEF0])
        return m
    # ST: the vendor ROM table at 0xF0000000, linking to Arm's Cortex-M0+ table.
    m = Model(target.get("dpidr", 0x0BC11477), 0x04770031, 0xF0000003, 0x410CC601)
    m.component(0xF0000000, ST, target.get("device_code", 0x466), 1, [0xE00FF000])
    m.component(0xE00FF000, ARM, 0x4C0, 1, [0xE000E000])
    m.component(0xE000E000, ARM, 0x008, 0xE, [])
    if family == "STM32G0":
        m.words(0x1FFF7500, [0xFF01FF00 | target.get("package", 7)])
        m.words(0x1FFF75E0, [0xFFFF0000 | target.get("flash_kb", 64)])
        if uid is None:
            m.lock(0x1FFF7590, 0x1FFF759C)
        else:
            m.words(0x1FFF7590, uid)
    return m


class FakeLink:
    """A CMSIS-DAP v2 interface with `model` (None: nothing answers) on its SWD lines."""

    def __init__(
        self, model: Model | None, packet_size: int = 64, *, select: int = 0, connect_fails: bool = False
    ) -> None:
        self.model = model
        self.packet_size = packet_size
        #: SELECT, which a line reset leaves alone: a non-zero DPBANKSEL (bits 3:0) banks CTRL/STAT out.
        self.select = select
        self.connect_fails = connect_fails
        self.ctrl = 0
        self.sticky = False
        self.csw = 0
        self.tar = 0
        self.closed = False
        #: Every command sent, for tests to check.
        self.commands: list[bytes] = []
        #: A multidrop target's bus: "swd" (from power-on), "dormant", or "woken" (a DP answers once selected).
        self.bus = "swd"
        #: The DP instance the last TARGETSEL selected, if any; a line reset deselects it.
        self.selected: int | None = None
        #: Every TARGETSEL value written.
        self.targetsels: list[int] = []
        #: How many power-up requests reached the Rescue DP (each resets the chip).
        self.rescue_resets = 0
        self._wire = ""
        self._ones = 0

    def transact(self, command: bytes) -> bytes:
        assert not self.closed
        assert len(command) <= self.packet_size, f"command of {len(command)} bytes, packet size {self.packet_size}"
        self.commands.append(command)
        op = command[0]
        if op == 0x00:
            if command[1] == 0xFF:
                return bytes([0, 2]) + struct.pack("<H", self.packet_size)
            return bytes([0, 0])
        if op == 0x02:
            return bytes([0x02, 1 if command[1] in (0, 1) and not self.connect_fails else 0])
        if op == 0x12:
            count = command[1] or 256
            bits = "".join(format(b, "08b")[::-1] for b in command[2:])[:count]
            if bits.startswith(TARGETSEL_REQUEST):
                self._targetsel(bits)
            else:
                self._swj(bits)
            return bytes([op, 0])
        if op in (0x03, 0x04, 0x11, 0x13):
            return bytes([op, 0])
        if op == 0x05:
            response = self._transfers(command)
            assert len(response) <= self.packet_size
            return response
        return bytes([0xFF])

    def _swj(self, bits: str) -> None:
        for bit in bits:
            self._wire = (self._wire + bit)[-len(WAKE_TO_SWD) :]
            self._ones = self._ones + 1 if bit == "1" else 0
            if self._ones == 50:  # a line reset
                self.selected = None
            if self._wire.endswith(TO_DORMANT):
                self.bus = "dormant"
            elif self.bus == "dormant" and self._wire.endswith(WAKE_TO_SWD):
                self.bus = "woken"

    def _targetsel(self, bits: str) -> None:
        """A TARGETSEL write sent as an SWJ sequence: the request, 5 turnaround and ACK cycles, the data and parity."""
        value = int(bits[13:45][::-1], 2)
        assert int(bits[45]) == value.bit_count() & 1, "TARGETSEL parity"
        self.targetsels.append(value)
        self._wire, self._ones = "", 0
        m = self.model
        if m is not None and m.multidrop_id is not None and self.bus == "woken":
            matches = value & 0x0FFFFFFF == m.multidrop_id & 0x0FFFFFFF
            self.selected = value >> 28 if matches else None

    def _dp(self) -> Model | None:
        """The model whose DP answers: on a multidrop target, the Rescue DP before the bus is woken, and the selected
        DP after."""
        m = self.model
        if m is None or m.rescue is None:
            return m
        if self.bus == "swd":
            return m.rescue
        if self.bus != "woken" or self.selected is None:
            return None
        return {0x0: m, 0xF: m.rescue}.get(self.selected)

    def _transfers(self, command: bytes) -> bytes:
        count = command[2]
        i, done, data = 3, 0, bytearray()
        for _ in range(count):
            req = command[i]
            i += 1
            value = None
            if not req & 0x02:
                value = struct.unpack("<I", command[i : i + 4])[0]
                i += 4
            ack, read = self._one(req, value)
            if ack != 1:
                return bytes([0x05, done, ack]) + bytes(data)
            if read is not None:
                data += struct.pack("<I", read)
            done += 1
        return bytes([0x05, done, 1]) + bytes(data)

    def _one(self, req: int, value: int | None) -> tuple[int, int | None]:
        m = self._dp()
        if m is None:
            return 7, None
        reg = (req >> 2 & 3) << 2
        if not req & 1:  # DP
            bank = self.select & 0xF
            ctrl_stat = reg == 0x4 and bank == 0
            if value is None:
                if reg == 0x0:
                    return 1, m.dpidr
                if ctrl_stat:
                    acks = 0xA0000000 if self.ctrl & 0x50000000 == 0x50000000 else 0
                    return 1, self.ctrl | acks | (0x20 if self.sticky else 0)
                if reg == 0x4 and bank == 2:
                    return 1, m.targetid or 0
                if reg == 0x4 and bank == 3:
                    return 1, m.dlpidr
                return 1, 0
            if reg == 0x0:
                if value & 0x1E:
                    self.sticky = False
            elif ctrl_stat and self.model is not None and m is self.model.rescue:
                if value & 0x10000000:  # CDBGPWRUPREQ
                    self.rescue_resets += 1
            elif ctrl_stat:
                self.ctrl = value
            elif reg == 0x8:
                self.select = value
            return 1, None
        if self.sticky:
            return 4, None
        reg |= self.select & 0xF0
        if self.select >> 24 != 0:
            return 1, None if value is not None else m.aps.get(self.select >> 24, {}).get(reg, 0)
        if value is not None:
            if reg == 0x00:
                self.csw = value
            elif reg == 0x04:
                self.tar = value
            else:
                raise AssertionError(f"write to AP register {reg:#x}: probectl only reads")
            return 1, None
        if m.disabled_ap is not None:
            return 1, m.disabled_ap
        if reg == 0xFC:
            return 1, m.ap_idr
        if reg == 0xF8:
            return 1, m.base
        if reg == 0x00:
            return 1, self.csw & ~0x40 | (0x40 if m.device_en else 0)
        if reg == 0x04:
            return 1, self.tar
        if reg == 0x0C:
            word = m.read(self.tar)
            if word is None:
                self.sticky = True
                return 4, None
            return 1, word
        return 1, 0

    def close(self) -> None:
        self.closed = True


def opener(world_path: str, log_path: str) -> Callable[[str], Link]:
    """An `open_usb` stand-in that reads the world file on each open."""

    def open_link(selector: str) -> Link:
        with open(log_path, "a") as log:
            log.write(f"dap {selector}\n")
        with open(world_path) as f:
            world = json.load(f)
        base = Selector.parse(selector).base
        probe = next(
            (p for p in world["probes"] if f"{p['vid']}:{p['pid']}:{p['serial']}".lower() == base.lower()), None
        )
        if probe is None:
            raise DapUnavailable(f"no USB device {base}")
        if probe.get("kind", "CMSIS-DAP") != "CMSIS-DAP":
            raise DapUnavailable("not a CMSIS-DAP v2 interface")
        if probe.get("inaccessible"):
            raise DapUnavailable(f"no permission to open USB device {base}: {PERMISSION_HINT}")
        if os.environ.get("FAKE_DAP_UNAVAILABLE"):
            raise DapUnavailable(os.environ["FAKE_DAP_UNAVAILABLE"])
        target = world["targets"].get(selector)
        return FakeLink(
            model(target) if target is not None else None, connect_fails=bool(os.environ.get("FAKE_DAP_CONNECT_FAILS"))
        )

    return open_link
