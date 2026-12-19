"""Direct identification reads on CMSIS-DAP v2 probe ports: the DPIDR, the ROM tables, CPUID and a few memory words,
in one attach and without probe-rs.

SWD and ADIv5 only, through MEM-AP 0. Memory access first checks that AP 0 is a MEM-AP with access to the system,
since a locked chip's disabled AP can acknowledge reads and return junk; on a locked chip, a vendor's control access
port (`chips.CTRL_APS`) may still say what it is. On a multidrop chip probectl knows (`chips.MULTIDROP`), attach
selects the debug port to read through with TARGETSEL. The caller holds the port's lease.

Identification only reads. Memory writes, core control and the Rescue DP reset are for reading an RP2040's flash ID
(`rp2040`), and nothing else uses them.
"""

from __future__ import annotations

import contextlib
import errno
import struct
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from probectl.chips import ARM, CTRL_APS, MULTIDROP, CtrlAp, Multidrop, multidrop_of, targetid_designer, vendor_name
from probectl.probe_rs import PERMISSION_HINT, Selector

# CMSIS-DAP command IDs.
DAP_INFO = 0x00
DAP_CONNECT = 0x02
DAP_DISCONNECT = 0x03
DAP_TRANSFER_CONFIGURE = 0x04
DAP_TRANSFER = 0x05
DAP_SWJ_CLOCK = 0x11
DAP_SWJ_SEQUENCE = 0x12
DAP_SWD_CONFIGURE = 0x13
#: DAP_Info ID for the probe's packet size.
INFO_PACKET_SIZE = 0xFF

# DP registers (bank 0, unless banked as below) and AP registers.
DP_DPIDR = 0x0
DP_ABORT = 0x0
DP_CTRL_STAT = 0x4
DP_SELECT = 0x8
#: TARGETID and DLPIDR: DP address 0x4 in DP banks 2 and 3 (SELECT.DPBANKSEL, DPv2).
DP_BANK_TARGETID = 2
DP_BANK_DLPIDR = 3
#: The SWD request byte of a TARGETSEL write (DP address 0xC), with its start, parity, stop and park bits.
TARGETSEL_REQUEST = 0x99
AP_CSW = 0x00
AP_TAR = 0x04
AP_DRW = 0x0C
AP_BASE = 0xF8
AP_IDR = 0xFC

#: ABORT: clear every sticky error flag.
ABORT_CLEAR = 0x1E
#: CTRL/STAT: request debug and system power-up, and the bits that acknowledge it.
POWER_UP_REQ = 0x50000000
POWER_UP_ACK = 0xA0000000
#: CSW for 32-bit accesses without address increment, the usual value for a Cortex-M MEM-AP.
CSW_32BIT = 0x23000002
#: CSW.DeviceEn: the MEM-AP may access the system (clear on a debug port locked by APPROTECT, say).
CSW_DEVICE_EN = 0x40
#: The IDR class field (bits 16:13) of a MEM-AP.
AP_CLASS_MEM = 0x8
#: CPUID's address in the System Control Space.
CPUID = 0xE000ED00
#: The Cortex-M debug registers and their bits below, as the Armv6-M and Armv7-M Architecture Reference Manuals give
#: them: halting control and status, core register selector and data.
DHCSR = 0xE000EDF0
DCRSR = 0xE000EDF4
DCRDR = 0xE000EDF8
#: DHCSR's write key, and its bits.
DBGKEY = 0xA05F0000
C_DEBUGEN = 1 << 0
C_HALT = 1 << 1
S_REGRDY = 1 << 16
S_HALT = 1 << 17
#: Set when the core has been reset since DHCSR was last read.
S_RESET_ST = 1 << 25
#: DCRSR.REGWnR: the core register transfer is a write.
REG_WRITE = 1 << 16
#: Core register numbers, as DCRSR.REGSEL selects them.
REG_SP = 13
REG_LR = 14
REG_PC = 15
REG_XPSR = 16
#: How many times to poll DHCSR for S_REGRDY.
REGRDY_POLLS = 100

#: The SWD clock, in Hz.
CLOCK_HZ = 1_000_000
#: JTAG-to-SWD switch: ≥50 ones, 0xE79E LSB first, ≥50 ones, then idle.
SWITCH_SEQUENCE = bytes([0xFF] * 7 + [0x9E, 0xE7] + [0xFF] * 7 + [0x00])


def _bits(*fields: tuple[int, int]) -> tuple[int, bytes]:
    """Pack `(value, bit count)` fields, each LSB first, into a bit count and the bytes DAP_SWJ_Sequence sends."""
    value = count = 0
    for v, n in fields:
        value |= (v & ((1 << n) - 1)) << count
        count += n
    return count, value.to_bytes((count + 7) // 8, "little")


# The dormant and multidrop sequences are ADIv5.2's (ARM IHI0031).
#: JTAG-to-dormant: ≥5 cycles high (≥50 here, so also an SWD line reset), then 0x33BBBBBA, 31 bits.
TO_DORMANT = _bits(((1 << 56) - 1, 56), (0x33BBBBBA, 31))
#: The 128-bit selection alert that wakes a dormant SWJ-DP.
SELECTION_ALERT = 0x19BC0EA2_E3DDAFE9_86852D95_6209F392
#: Dormant-to-SWD: ≥8 cycles high, the selection alert, 4 cycles low, then the SWD activation code 0x1A.
TO_SWD = _bits((0xFF, 8), (SELECTION_ALERT, 128), (0, 4), (0x1A, 8))
#: SWD line reset: ≥50 cycles high, then idle (≥2 cycles low).
LINE_RESET = _bits(((1 << 56) - 1, 56), (0, 8))
#: How many times to poll CTRL/STAT for the power-up acknowledgement.
POWER_UP_POLLS = 100
#: How deep the ROM-table walk goes below the AP's table.
ROM_DEPTH = 2

# Transfer acknowledgements.
ACK_OK = 1
ACK_WAIT = 2
ACK_FAULT = 4
ACK_NONE = 7


class DapError(Exception):
    """A CMSIS-DAP command or SWD transfer failed."""


class NoTarget(DapError):
    """Nothing answered on the port's SWD lines."""


class Locked(DapError):
    """AP 0 can't reach the system: the debug port is most likely locked (Nordic's APPROTECT, say)."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"{reason}; is the debug port locked?")
        #: What the check found, without the question.
        self.reason = reason


class DapUnavailable(DapError):
    """The port can't be opened for direct reads (pyusb or libusb missing, the device or interface not found)."""


class Link(Protocol):
    """One CMSIS-DAP v2 interface: send a command, get its response."""

    def transact(self, command: bytes) -> bytes:
        """Send one command packet and return its response packet."""
        ...

    def close(self) -> None:
        """Release the interface."""
        ...


#: Opens the CMSIS-DAP interface at a probe-rs selector.
Opener = Callable[[str], Link]


class UsbLink:
    """A CMSIS-DAP v2 interface on USB, through pyusb (and the system's libusb)."""

    TIMEOUT_MS = 2000

    def __init__(self, selector: str) -> None:
        try:
            import usb.core
            import usb.util
        except ImportError:
            raise DapUnavailable("pyusb isn't installed") from None
        self._util: Any = usb.util
        self._usb_error: Any = usb.core.USBError
        #: Whether reading a device's serial number was refused for lack of permission.
        self._denied = False
        sel = Selector.parse(selector)
        try:
            devices = list(usb.core.find(find_all=True, idVendor=int(sel.vid, 16), idProduct=int(sel.pid, 16)))
        except usb.core.NoBackendError:
            raise DapUnavailable("libusb isn't installed") from None
        except usb.core.USBError as e:
            raise DapUnavailable(f"can't list USB devices: {e}") from None
        dev = next((d for d in devices if sel.serial is None or self._serial(d) == sel.serial), None)
        if dev is None:
            if self._denied:
                raise DapUnavailable(f"no permission to open USB device {sel.base}: {PERMISSION_HINT}")
            raise DapUnavailable(f"no USB device {sel.base}")
        try:
            intf = self._interface(dev, sel.interface)
            self._util.claim_interface(dev, intf)
        except usb.core.USBError as e:
            if e.errno == errno.EACCES:
                raise DapUnavailable(f"no permission to open {selector}: {PERMISSION_HINT}") from None
            raise DapUnavailable(f"can't open {selector}: {e}") from None
        self._dev = dev
        self._intf = intf
        self._out = self._endpoint(intf, usb.util.ENDPOINT_OUT)
        self._in = self._endpoint(intf, usb.util.ENDPOINT_IN)
        self._size = 64

    def _serial(self, dev: Any) -> str | None:
        try:
            return str(self._util.get_string(dev, dev.iSerialNumber))
        except self._usb_error as e:
            self._denied = self._denied or e.errno == errno.EACCES
            return None
        except Exception:
            return None

    def _interface(self, dev: Any, number: int | None) -> Any:
        cfg = dev.get_active_configuration()
        for intf in cfg:
            if number is not None and intf.bInterfaceNumber != number:
                continue
            name = self._util.get_string(dev, intf.iInterface) if intf.iInterface else ""
            if "CMSIS-DAP" in (name or "") and intf.bNumEndpoints >= 2:
                return intf
            if number is not None:
                raise DapUnavailable(f"interface {number} isn't CMSIS-DAP v2 ({name or 'unnamed'})")
        raise DapUnavailable("no CMSIS-DAP v2 interface")

    def _endpoint(self, intf: Any, direction: int) -> Any:
        util = self._util
        ep = util.find_descriptor(intf, custom_match=lambda e: util.endpoint_direction(e.bEndpointAddress) == direction)
        if ep is None:
            raise DapUnavailable("CMSIS-DAP interface without bulk endpoints")
        return ep

    def set_packet_size(self, size: int) -> None:
        """Read responses of up to `size` bytes (the probe's packet size)."""
        self._size = size

    def transact(self, command: bytes) -> bytes:
        """Send one command packet and return its response packet."""
        import usb.core

        try:
            self._out.write(command, timeout=self.TIMEOUT_MS)
            return bytes(self._in.read(max(self._size, 64), timeout=self.TIMEOUT_MS))
        except usb.core.USBError as e:
            raise DapError(f"USB transfer failed: {e}") from None

    def close(self) -> None:
        """Release the interface and the device."""
        try:
            self._util.release_interface(self._dev, self._intf)
        finally:
            self._util.dispose_resources(self._dev)


def open_usb(selector: str) -> Link:
    """Open the CMSIS-DAP v2 interface at `selector` (`VID:PID-INTERFACE:SERIAL`)."""
    return UsbLink(selector)


def _ack_text(ack: int) -> str:
    return {ACK_WAIT: "WAIT", ACK_FAULT: "FAULT", ACK_NONE: "no ACK"}.get(ack & 7, f"ack {ack:#x}")


class Dap:
    """SWD register access and memory reads through a CMSIS-DAP `Link`."""

    def __init__(self, link: Link) -> None:
        self.link = link
        self.packet_size = 64
        self._select: int | None = None
        #: Whether attach requested debug power-up, which close withdraws.
        self._powered = False
        self.dpidr: int | None = None
        #: The DP's TARGETID (DPv2), if one was read.
        self.targetid: int | None = None
        #: The multidrop chip whose debug port attach selected, if it did.
        self.multidrop: Multidrop | None = None
        #: Whether AP 0 has been checked to be a MEM-AP with access to the system, since attach.
        self._mem_ap_checked = False

    def _command(self, command: bytes) -> bytes:
        response = self.link.transact(command)
        if not response or response[0] != command[0]:
            raise DapError(f"bad response to CMSIS-DAP command {command[0]:#04x}")
        return response

    def _ok(self, command: bytes, what: str) -> None:
        response = self._command(command)
        if len(response) < 2 or response[1] != 0:
            raise DapError(f"{what} failed")

    def attach(self) -> int:
        """Connect in SWD mode, switch the target to SWD, read the DPIDR (and on DPv2, TARGETID) and power up debug
        (until `close`). Returns the DPIDR.

        On a multidrop chip in `chips.MULTIDROP`, the debug port that answered isn't powered up: attach selects the
        chip's own with TARGETSEL, and checks that it answers as that one. A port where nothing answers is tried as
        each multidrop chip too.

        Raises `NoTarget` when nothing answers the DPIDR read, and `DapError` when a selected debug port isn't the one
        asked for.
        """
        self.dpidr = self.targetid = self.multidrop = None
        self._connect()
        self._swj((len(SWITCH_SEQUENCE) * 8, SWITCH_SEQUENCE), "the line reset")
        try:
            dpidr = self.dp_read(DP_DPIDR)
        except DapError as e:
            if not any(self._selects(chip) for chip in MULTIDROP):
                raise NoTarget(f"nothing answers ({e})") from None
        else:
            self.dpidr = dpidr
            self._clear_errors()
            if dpidr >> 12 & 0xF >= 2:
                targetid = self._read_banked(DP_BANK_TARGETID)
                multidrop = multidrop_of(targetid)
                if multidrop is not None:
                    try:
                        self._select_target(multidrop, multidrop.targetsel)
                    except NoTarget as e:  # a debug port did answer: not an empty port
                        raise DapError(str(e)) from None
                elif targetid & 1:  # bit 0 reads as one in an implemented TARGETID
                    self.targetid = targetid
        return self._power_up()

    def _connect(self) -> None:
        info = self._command(bytes([DAP_INFO, INFO_PACKET_SIZE]))
        if len(info) >= 4 and info[1] == 2:
            self.packet_size = struct.unpack("<H", info[2:4])[0] or 64
            if hasattr(self.link, "set_packet_size"):
                self.link.set_packet_size(self.packet_size)
        if self._command(bytes([DAP_CONNECT, 1]))[1:2] != b"\x01":
            raise DapError("the probe can't connect in SWD mode")
        self._ok(bytes([DAP_SWJ_CLOCK]) + struct.pack("<I", CLOCK_HZ), "setting the SWD clock")
        self._ok(bytes([DAP_TRANSFER_CONFIGURE, 0]) + struct.pack("<HH", 0x40, 0), "configuring transfers")
        self._ok(bytes([DAP_SWD_CONFIGURE, 0]), "configuring SWD")

    def _swj(self, sequence: tuple[int, bytes], what: str) -> None:
        count, data = sequence
        self._ok(bytes([DAP_SWJ_SEQUENCE, count & 0xFF]) + data, what)

    def _clear_errors(self) -> None:
        # SELECT survives a line reset: zero it so CTRL/STAT is in DP bank 0 (and AP 0 bank 0 is selected).
        self.dp_write(DP_ABORT, ABORT_CLEAR)
        self.dp_write(DP_SELECT, 0)
        self._select = 0

    def _read_banked(self, bank: int) -> int:
        """Read DP address 0x4 in DP bank `bank`, then select bank 0 again."""
        self.dp_write(DP_SELECT, bank)
        self._select = None
        try:
            return self.dp_read(DP_CTRL_STAT)
        finally:
            self.dp_write(DP_SELECT, 0)
            self._select = 0

    def _select_target(self, chip: Multidrop, targetsel: int) -> None:
        """Wake the bus from dormant, select the debug port of `chip` that `targetsel` names, and read its DPIDR, then
        check that its TARGETID and DLPIDR name it.

        Raises `NoTarget` if nothing answers, and `DapError` if what answers isn't that debug port.
        """
        self._mem_ap_checked = False
        self._swj(TO_DORMANT, "the JTAG-to-dormant sequence")
        self._swj(TO_SWD, "the dormant-to-SWD wake-up")
        self._swj(LINE_RESET, "the line reset")
        self._targetsel(targetsel)
        try:
            self.dpidr = self.dp_read(DP_DPIDR)
        except DapError as e:
            raise NoTarget(f"nothing answers as {chip.name} ({e})") from None
        self._clear_errors()
        targetid = self._read_banked(DP_BANK_TARGETID)
        dlpidr = self._read_banked(DP_BANK_DLPIDR)
        if not chip.matches(targetid) or dlpidr >> 28 != targetsel >> 28:
            raise DapError(
                f"TARGETSEL {targetsel:#010x} ({chip.name}) selected a debug port with TARGETID "
                f"{targetid:#010x} and DLPIDR {dlpidr:#010x}"
            )
        self.targetid = targetid
        self.multidrop = chip

    def _selects(self, chip: Multidrop) -> bool:
        """Select `chip`'s debug port (`_select_target`); False if nothing answers."""
        try:
            self._select_target(chip, chip.targetsel)
        except NoTarget:
            return False
        return True

    def select(self, chip: Multidrop, targetsel: int | None = None) -> int:
        """Select a debug port of the multidrop `chip` (by default the one probectl reads it through) as attach does,
        and power it up. Returns its DPIDR.

        Raises `ValueError` for the chip's Rescue DP (see `rescue_reset`), `NoTarget` if nothing answers and
        `DapError` if what answers isn't that debug port.
        """
        targetsel = chip.targetsel if targetsel is None else targetsel
        if targetsel == chip.rescue:
            raise ValueError("the Rescue DP is only powered up to reset the chip: use rescue_reset")
        self._withdraw_power_up()
        self._select_target(chip, targetsel)
        return self._power_up()

    def rescue_reset(self, chip: Multidrop) -> int:
        """Reset the whole multidrop `chip` through its Rescue DP (a debug power-up request, then its withdrawal), then
        select and power up its usual debug port again (`select`). Returns that port's DPIDR.

        Raises `ValueError` if the chip has no Rescue DP, and `DapError` if the Rescue DP doesn't answer or acknowledge
        the request, or the usual port doesn't answer afterwards.
        """
        if chip.rescue is None:
            raise ValueError(f"{chip.name} has no Rescue DP")
        self._withdraw_power_up()
        self._select_target(chip, chip.rescue)
        self.dp_write(DP_CTRL_STAT, POWER_UP_REQ)
        try:
            for _ in range(POWER_UP_POLLS):
                if self.dp_read(DP_CTRL_STAT) & POWER_UP_ACK == POWER_UP_ACK:
                    break
            else:
                raise DapError("the Rescue DP doesn't acknowledge debug power-up")
        finally:
            self.dp_write(DP_CTRL_STAT, 0)
        return self.select(chip)

    def _targetsel(self, value: int) -> None:
        """Write TARGETSEL as one raw sequence: no debug port acknowledges it, so a DAP_Transfer would stop at the ACK.

        The turnaround and ACK cycles are driven high, as no target drives them. Not DAP_SWD_Sequence: some probes
        lose TARGETSEL split into its phases.
        """
        sequence = _bits((TARGETSEL_REQUEST, 8), (0x1F, 5), (value, 32), (value.bit_count() & 1, 1), (0, 2))
        self._swj(sequence, "the TARGETSEL write")

    def _power_up(self) -> int:
        """Request debug power-up and wait for it. Returns the DPIDR."""
        assert self.dpidr is not None
        self._mem_ap_checked = False
        self._powered = True
        self.dp_write(DP_CTRL_STAT, POWER_UP_REQ)
        for _ in range(POWER_UP_POLLS):
            if self.dp_read(DP_CTRL_STAT) & POWER_UP_ACK == POWER_UP_ACK:
                break
        else:
            raise DapError("the target doesn't acknowledge debug power-up")
        return self.dpidr

    def _withdraw_power_up(self) -> None:
        if self._powered:
            self._powered = False
            with contextlib.suppress(DapError):
                self.dp_write(DP_CTRL_STAT, 0)

    def close(self) -> None:
        """Withdraw the power-up request (leaving the target's debug domain as it was), disconnect and release the
        link."""
        try:
            self._withdraw_power_up()
            self.link.transact(bytes([DAP_DISCONNECT]))
        except DapError:
            pass
        finally:
            self.link.close()

    def __enter__(self) -> Dap:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def transfer(self, requests: Sequence[tuple[int, int | None]]) -> list[int]:
        """Run SWD transfers, `(request, data)` with data None for a read, and return the values read.

        Splits them into packets the probe takes. A FAULT clears the sticky errors (ABORT) and raises `DapError`.
        """
        values: list[int] = []
        start = 0
        while start < len(requests):
            end, out, back = start, 3, 3
            while end < len(requests) and end - start < 255:
                _req, data = requests[end]
                o = 1 + (4 if data is not None else 0)
                b = 4 if data is None else 0
                if out + o > self.packet_size or back + b > self.packet_size:
                    break
                out, back, end = out + o, back + b, end + 1
            values += self._transfer_packet(requests[start:end])
            start = end
        return values

    def _transfer_packet(self, requests: Sequence[tuple[int, int | None]]) -> list[int]:
        command = bytearray([DAP_TRANSFER, 0, len(requests)])
        for req, data in requests:
            command.append(req)
            if data is not None:
                command += struct.pack("<I", data)
        response = self._command(bytes(command))
        if len(response) < 3:
            raise DapError("short DAP_Transfer response")
        done, ack = response[1], response[2]
        if done != len(requests) or ack != ACK_OK:
            if ack & 7 == ACK_FAULT:
                self._select = None
                self._transfer_packet([(_dp_request(DP_ABORT, read=False), ABORT_CLEAR)])
            what = "protocol error" if ack & 8 else _ack_text(ack)
            raise DapError(f"SWD transfer {done + 1} of {len(requests)} failed: {what}")
        reads = sum(1 for _, data in requests if data is None)
        payload = response[3 : 3 + 4 * reads]
        if len(payload) < 4 * reads:
            raise DapError("short DAP_Transfer response")
        return list(struct.unpack(f"<{reads}I", payload))

    def dp_read(self, address: int) -> int:
        """Read a DP register."""
        return self.transfer([(_dp_request(address, read=True), None)])[0]

    def dp_write(self, address: int, value: int) -> None:
        """Write a DP register."""
        self.transfer([(_dp_request(address, read=False), value)])

    def _selecting(self, ap: int, address: int) -> list[tuple[int, int | None]]:
        select = ap << 24 | (address & 0xF0)
        if select == self._select:
            return []
        self._select = select
        return [(_dp_request(DP_SELECT, read=False), select)]

    def ap_read(self, ap: int, address: int) -> int:
        """Read an AP register."""
        return self.transfer([*self._selecting(ap, address), (_ap_request(address, read=True), None)])[-1]

    def ap_write(self, ap: int, address: int, value: int) -> None:
        """Write an AP register."""
        self.transfer([*self._selecting(ap, address), (_ap_request(address, read=False), value)])

    def check_mem_ap(self) -> None:
        """Check, once per attach, that AP 0 is a MEM-AP (its IDR class) with access to the system (CSW.DeviceEn).

        Raises `Locked` if it isn't: the debug port is most likely locked. A locked nRF52's disabled AP acknowledges
        every read and returns `0x23000000`, which would otherwise pass for memory contents.
        """
        if self._mem_ap_checked:
            return
        idr = self.ap_read(0, AP_IDR)
        if idr >> 13 & 0xF != AP_CLASS_MEM:
            raise Locked(f"AP 0 isn't a MEM-AP (IDR {idr:#010x})")
        self.ap_write(0, AP_CSW, CSW_32BIT)
        csw = self.ap_read(0, AP_CSW)
        if not csw & CSW_DEVICE_EN:
            raise Locked(f"AP 0 has no access to the system (CSW {csw:#010x})")
        self._mem_ap_checked = True

    def read_at(self, addresses: Sequence[int]) -> list[int]:
        """Read the 32-bit word at each address, through MEM-AP 0. Raises `DapError` if AP 0 can't read memory
        (`check_mem_ap`)."""
        self.check_mem_ap()
        requests = [*self._selecting(0, AP_CSW), (_ap_request(AP_CSW, read=False), CSW_32BIT)]
        for address in addresses:
            requests += [(_ap_request(AP_TAR, read=False), address), (_ap_request(AP_DRW, read=True), None)]
        return self.transfer(requests)

    def read_words(self, address: int, words: int) -> list[int]:
        """Read `words` consecutive 32-bit words at `address`."""
        return self.read_at([address + 4 * i for i in range(words)])

    def write_at(self, writes: Sequence[tuple[int, int]]) -> None:
        """Write each `(address, value)` 32-bit word, in order, through MEM-AP 0. Raises `DapError` if AP 0 can't reach
        memory (`check_mem_ap`) or a write fails."""
        self.check_mem_ap()
        requests = [*self._selecting(0, AP_CSW), (_ap_request(AP_CSW, read=False), CSW_32BIT)]
        for address, value in writes:
            requests += [(_ap_request(AP_TAR, read=False), address), (_ap_request(AP_DRW, read=False), value)]
        self.transfer(requests)

    def halt(self, timeout: float) -> None:
        """Halt the core, and wait for it to stop (`wait_halted`)."""
        self.write_at([(DHCSR, DBGKEY | C_DEBUGEN | C_HALT)])
        self.wait_halted(timeout)

    def run(self) -> None:
        """Let a halted core run, with halting debug still enabled: a `bkpt` halts it again."""
        self.write_at([(DHCSR, DBGKEY | C_DEBUGEN)])

    def end_debug(self) -> None:
        """Let the core run with halting debug disabled."""
        self.write_at([(DHCSR, DBGKEY)])

    def wait_halted(self, timeout: float) -> None:
        """Wait up to `timeout` seconds for the core to halt. Raises `DapError` if it doesn't."""
        deadline = time.monotonic() + timeout
        while not self.read_at([DHCSR])[0] & S_HALT:
            if time.monotonic() > deadline:
                raise DapError(f"the core didn't halt within {timeout * 1000:.0f} ms")

    def read_core_register(self, number: int) -> int:
        """Read a halted core's register `number` (`REG_SP`, say)."""
        self.write_at([(DCRSR, number)])
        self._wait_regrdy()
        return self.read_at([DCRDR])[0]

    def write_core_register(self, number: int, value: int) -> None:
        """Write a halted core's register `number` (`REG_SP`, say)."""
        self.write_at([(DCRDR, value), (DCRSR, number | REG_WRITE)])
        self._wait_regrdy()

    def _wait_regrdy(self) -> None:
        for _ in range(REGRDY_POLLS):
            if self.read_at([DHCSR])[0] & S_REGRDY:
                return
        raise DapError("the core register transfer didn't complete")


def _dp_request(address: int, *, read: bool) -> int:
    return (0x02 if read else 0x00) | (address >> 2 & 3) << 2


def _ap_request(address: int, *, read: bool) -> int:
    return 0x01 | (0x02 if read else 0x00) | (address >> 2 & 3) << 2


@dataclass(frozen=True)
class RomTable:
    """A CoreSight component found in the ROM-table walk: its base, designer (JEP106) and part number."""

    base: int
    jep106: tuple[int, int]
    part: int
    #: Component class: 1 for a ROM table.
    cls: int

    @property
    def vendor(self) -> str:
        """The designer's name."""
        return vendor_name(self.jep106)


@dataclass(frozen=True)
class CtrlApRead:
    """What a vendor's control access port said."""

    ctrl_ap: CtrlAp
    #: Whether its status says the chip is protected.
    protected: bool
    #: The chip's part number (device code).
    part: int


@dataclass(frozen=True)
class Probed:
    """What one attach read from a target."""

    dpidr: int
    ap_idr: int
    base: int
    #: Every ROM table in the walk, the AP's first.
    rom_tables: tuple[RomTable, ...]
    cpuid: int | None
    #: Why AP 0 can't read memory (`Locked.reason`), when it can't.
    locked: str | None = None
    #: The control access port read on a locked chip, if one answered.
    ctrl_ap: CtrlApRead | None = None
    #: The DP's TARGETID, if it has one.
    targetid: int | None = None

    @property
    def vendor_table(self) -> RomTable | None:
        """The first ROM table not designed by Arm: the chip vendor's, whose part number is the device code."""
        return next((t for t in self.rom_tables if t.vendor != ARM), None)

    @property
    def designers(self) -> tuple[str, ...]:
        """The vendors named in the ROM tables, Arm left out, in walk order, then the control access port's and the
        TARGETID's."""
        named = [t.vendor for t in self.rom_tables if t.vendor != ARM]
        if self.ctrl_ap is not None:
            named.append(self.ctrl_ap.ctrl_ap.designer)
        if self.targetid is not None and (designer := targetid_designer(self.targetid)) is not None:
            named.append(designer)
        return tuple(dict.fromkeys(named))


def _component(dap: Dap, base: int) -> RomTable:
    pidr4, pidr0, pidr1, pidr2, cidr1 = dap.read_at(
        [base + 0xFD0, base + 0xFE0, base + 0xFE4, base + 0xFE8, base + 0xFF4]
    )
    part = (pidr0 & 0xFF) | (pidr1 & 0xF) << 8
    code = (pidr1 >> 4 & 0xF) | (pidr2 & 0x7) << 4
    return RomTable(base, (pidr4 & 0xF, code), part, (cidr1 >> 4) & 0xF)


def _walk(dap: Dap, base: int, depth: int, found: list[RomTable]) -> None:
    try:
        table = _component(dap, base)
    except DapError:
        return
    if table.cls != 1:
        return
    found.append(table)
    if depth >= ROM_DEPTH:
        return
    for i in range(0, 960, 8):
        try:
            entries = dap.read_words(base + 4 * i, 8)
        except DapError:
            return
        for entry in entries:
            if entry == 0:
                return
            if entry & 1:
                _walk(dap, (base + (entry & 0xFFFFF000)) & 0xFFFFFFFF, depth + 1, found)


def read_ctrl_ap(dap: Dap) -> CtrlApRead | None:
    """Read the first control access port in `chips.CTRL_APS` whose IDR matches, if any does."""
    for ctrl in CTRL_APS:
        try:
            if dap.ap_read(ctrl.ap, AP_IDR) != ctrl.idr:
                continue
            return CtrlApRead(ctrl, dap.ap_read(ctrl.ap, ctrl.status) != 0, dap.ap_read(ctrl.ap, ctrl.part))
        except DapError:
            continue
    return None


def probe_target(dap: Dap) -> Probed:
    """Read what identifies the target on an attached `Dap`: AP 0's IDR and BASE, the ROM tables and CPUID; or, if AP
    0 can't read memory (`Locked`), why, and what a control access port says. The TARGETID is attach's."""
    assert dap.dpidr is not None, "attach first"
    ap_idr = dap.ap_read(0, AP_IDR)
    base = dap.ap_read(0, AP_BASE)
    try:
        dap.check_mem_ap()
    except Locked as e:
        return Probed(dap.dpidr, ap_idr, base, (), None, e.reason, read_ctrl_ap(dap), dap.targetid)
    except DapError:
        pass  # not a verdict on the AP: the walk and CPUID read below try again
    tables: list[RomTable] = []
    if base not in (0, 0xFFFFFFFF):
        _walk(dap, base & 0xFFFFF000, 0, tables)
    try:
        cpuid: int | None = dap.read_at([CPUID])[0] or None
    except DapError:
        cpuid = None
    return Probed(dap.dpidr, ap_idr, base, tuple(tables), cpuid, targetid=dap.targetid)
