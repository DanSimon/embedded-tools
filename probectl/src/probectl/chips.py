"""The chips probectl can identify: vendors by JEP106 code, Cortex-M cores by CPUID, the chip families it knows (by
device code, how to read their unique ID, and for some their flash size and package), the control access ports that
identify a locked chip, and the multidrop chips whose debug port it selects with TARGETSEL.

Adding a family means adding a `Family` entry here, with addresses measured on a real board.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal

#: Vendor names by JEP106 code (continuation count, identity code), as probe-rs names them.
VENDORS: dict[tuple[int, int], str] = {
    (4, 0x3B): "ARM Ltd",
    (0, 0x20): "STMicroelectronics",
    (2, 0x44): "Nordic VLSI ASA",
    (0, 0x15): "NXP (Philips)",
    (9, 0x13): "Raspberry Pi Trading Ltd",
}
#: The vendor of Arm's own debug components, which says nothing about the chip's vendor.
ARM = "ARM Ltd"
RASPBERRY_PI = "Raspberry Pi Trading Ltd"

#: Cortex-M cores by CPUID part number (bits 15:4).
CORES: dict[int, str] = {
    0xC20: "Cortex-M0",
    0xC60: "Cortex-M0+",
    0xC21: "Cortex-M1",
    0xC23: "Cortex-M3",
    0xC24: "Cortex-M4",
    0xC27: "Cortex-M7",
    0xD20: "Cortex-M23",
    0xD21: "Cortex-M33",
    0xD22: "Cortex-M55",
    0xD23: "Cortex-M85",
}


def vendor_name(jep106: tuple[int, int]) -> str:
    """The vendor with this JEP106 code, or `JEP106 bank:code` for one probectl doesn't know."""
    return VENDORS.get(jep106) or f"JEP106 {jep106[0]}:{jep106[1]:#04x}"


def targetid_designer(targetid: int) -> str | None:
    """The vendor a DP's TARGETID names (TDESIGNER, bits 11:1), or None for none or Arm."""
    field = targetid >> 1 & 0x7FF
    if field == 0:
        return None
    name = vendor_name((field >> 7, field & 0x7F))
    return None if name == ARM else name


def targetid_part(targetid: int) -> int:
    """A TARGETID's part number (TPARTNO, bits 27:12)."""
    return targetid >> 12 & 0xFFFF


def core_name(cpuid: int) -> str | None:
    """The Cortex-M core a CPUID value names, if it's an Arm core probectl knows."""
    if cpuid >> 24 != 0x41:
        return None
    return CORES.get((cpuid >> 4) & 0xFFF)


@dataclass(frozen=True)
class Word:
    """A value in one 32-bit word: the word at `address`, masked with `mask`."""

    address: int
    mask: int = 0xFFFFFFFF


@dataclass(frozen=True)
class Line:
    """The chip lines one device code covers: `name` (STM32G03x/G04x), the probe-rs chip-name prefixes they have,
    and the package codes probectl knows, as the pin-count letter in their chip names."""

    name: str
    prefixes: tuple[str, ...]
    pins: Mapping[int, str] = field(default_factory=dict)
    #: probe-rs chip names the prefixes cover that aren't another chip of the line (a target variant).
    excluded: tuple[str, ...] = ()


#: Splits the part of a chip name after its line prefix into its pin-count letter and flash size in KB.
NameParts = Callable[[str], tuple[str | None, int | None]]


#: A routine that reads a family's unique ID, by name (see `Family.uid_read`).
UidRoutine = Literal["rp2040-flash"]


@dataclass(frozen=True)
class Family:
    """A chip family probectl knows, whose unique ID is `uid_words` 32-bit words at `uid_address`, or else is read by
    the routine `uid_read` (neither: the chip has no unique ID)."""

    name: str
    #: The vendor of the family's chips, as `VENDORS` names it.
    designer: str
    #: Lowercase prefixes of the family's probe-rs chip names.
    prefixes: tuple[str, ...]
    uid_address: int | None
    uid_words: int
    #: A probe-rs chip name to read the unique ID as when the ROM table names the family's vendor but not a device
    #: code probectl knows. Scan tries such families only on a chip of their vendor.
    attach_chip: str | None = None
    #: The family's device codes (vendor ROM-table part numbers) and the lines each covers.
    lines: Mapping[int, Line] = field(default_factory=dict)
    flash_kb: Word | None = None
    package: Word | None = None
    #: How the family's chip names encode pin count and flash size, if they do.
    name_parts: NameParts | None = None
    #: The routine that reads the unique ID, for a family whose ID isn't at an address. Only scan runs it, on a
    #: CMSIS-DAP probe: it can disturb the chip (`rp2040-flash` reboots it).
    uid_read: UidRoutine | None = None

    @property
    def uid_kind(self) -> Literal["address", "routine"] | None:
        """How the family's unique ID is read: at an address, by a routine (`uid_read`), or not at all (None)."""
        if self.uid_address is not None:
            return "address"
        return "routine" if self.uid_read is not None else None


#: STM32 flash-size codes, the last character of a chip name such as STM32G030C8, in KB.
ST_FLASH_CODES: dict[str, int] = {
    "4": 16,
    "6": 32,
    "8": 64,
    "B": 128,
    "Z": 192,
    "C": 256,
    "D": 384,
    "E": 512,
    "F": 768,
    "G": 1024,
    "H": 1536,
    "I": 2048,
}


def st_name_parts(rest: str) -> tuple[str | None, int | None]:
    """STM32 names: after the line (STM32G030) come the pin-count letter (C) and the flash-size code (8)."""
    pins = rest[0] if rest else None
    flash = ST_FLASH_CODES.get(rest[1]) if len(rest) > 1 else None
    return pins, flash


NORDIC = "Nordic VLSI ASA"
ST = "STMicroelectronics"

#: The chip families probectl knows. On a chip whose device code it doesn't know, scan tries the ones of its vendor
#: with an `attach_chip`, in this order.
FAMILIES: tuple[Family, ...] = (
    # Nordic's ROM-table part numbers, as measured: nRF52833 0x00D, nRF52840 0x008, nRF54L15 0x01C.
    Family(
        "nRF52",
        NORDIC,
        ("nrf52",),
        0x10000060,
        2,
        "nRF52833_xxAA",
        lines={0x00D: Line("nRF52833", ("nRF52833",)), 0x008: Line("nRF52840", ("nRF52840",))},
    ),
    Family("nRF54L", NORDIC, ("nrf54l",), 0x00FFC304, 2, "nRF54L15", lines={0x01C: Line("nRF54L15", ("nRF54L15",))}),
    Family("nRF53", NORDIC, ("nrf53",), 0x00FF0204, 2, "nRF5340_xxAA"),
    Family("nRF91", NORDIC, ("nrf91",), 0x00FF0204, 2, "nRF9160_xxAA"),
    Family("nRF51", NORDIC, ("nrf51",), 0x10000060, 2, "nRF51822_xxAA"),
    # RM0444/RM0454: every G0 line has the same system-memory layout. Measured on STM32G030C8 (0x466, package 7).
    Family(
        "STM32G0",
        ST,
        ("stm32g0",),
        0x1FFF7590,
        3,
        lines={
            0x466: Line("STM32G03x/G04x", ("STM32G030", "STM32G031", "STM32G041"), {7: "C"}),
            0x456: Line("STM32G05x/G06x", ("STM32G050", "STM32G051", "STM32G061")),
            0x460: Line("STM32G07x/G08x", ("STM32G070", "STM32G071", "STM32G081")),
            0x467: Line("STM32G0Bx/G0Cx", ("STM32G0B0", "STM32G0B1", "STM32G0C1")),
        },
        flash_kb=Word(0x1FFF75E0, 0xFFFF),
        package=Word(0x1FFF7500, 0x1F),
        name_parts=st_name_parts,
    ),
    # Known by TARGETID (part number 0x1002): its Cortex-M0+ has only Arm's ROM table. The chip has no unique ID: the
    # board's is its QSPI flash's, read with the chip reset (`rp2040`).
    Family(
        "RP2040",
        RASPBERRY_PI,
        ("rp2040",),
        None,
        0,
        lines={0x1002: Line("RP2040", ("RP2040",), excluded=("RP2040_SELFDEBUG",))},
        uid_read="rp2040-flash",
    ),
)


@dataclass(frozen=True)
class CtrlAp:
    """A vendor's control access port, which still answers when the debug port is locked: where it is, its IDR, and
    the offsets of its protection status (non-zero: protected) and part number (the device code)."""

    designer: str
    #: What the vendor calls the protection (APPROTECT).
    protection: str
    ap: int
    idr: int
    status: int
    part: int


#: Control access ports scan reads on a locked target. Measured on nRF54L15: the part number is the ROM-table one.
CTRL_APS: tuple[CtrlAp, ...] = (CtrlAp(NORDIC, "APPROTECT", 2, 0x32880000, 0x014, 0x030),)


@dataclass(frozen=True)
class Multidrop:
    """A chip whose debug ports share a multidrop SWD bus, so that one must be selected (TARGETSEL) before use: the
    TARGETID its debug ports read, and the TARGETSEL of the one probectl reads the chip through."""

    name: str
    #: TARGETID; its designer and part number (bits 27:0) identify the chip, whatever its revision.
    targetid: int
    #: TARGETID's bits 27:0 and the instance (TINSTANCE, bits 31:28) of the debug port to select.
    targetsel: int
    #: The TARGETSEL of the chip's Rescue DP, whose power-up request resets the whole chip, if it has one.
    rescue: int | None = None

    def matches(self, targetid: int) -> bool:
        """Whether a debug port reading this TARGETID is one of this chip's."""
        return targetid & 0x0FFFFFFF == self.targetid & 0x0FFFFFFF


#: Multidrop chips. On a DPv2 target whose TARGETID is one of these, attach selects the debug port named here, never
#: powering up the one that answered a plain line reset: that's whichever the last host left the bus on, and on an
#: RP2040 can be the Rescue DP, where a power-up request resets the chip (RP2040 datasheet, "Rescue DP"). The
#: RP2040's values are its datasheet's, and measured: every one of its debug ports reads TARGETID 0x01002927, and the
#: Rescue DP's DLPIDR has instance 0xF.
MULTIDROP: tuple[Multidrop, ...] = (Multidrop("RP2040", 0x01002927, 0x01002927, rescue=0xF1002927),)


def multidrop_of(targetid: int) -> Multidrop | None:
    """The multidrop chip whose debug ports read this TARGETID, if probectl knows it."""
    return next((m for m in MULTIDROP if m.matches(targetid)), None)


def family_named(name: str | None) -> Family | None:
    """The family called `name`, if there is one."""
    return next((f for f in FAMILIES if f.name == name), None)


def family_of(chip: str | None) -> Family | None:
    """The family `chip` (a probe-rs chip name) belongs to, if probectl knows it."""
    if not chip:
        return None
    lower = chip.lower()
    for family in FAMILIES:
        if lower.startswith(family.prefixes):
            return family
    return None


def family_by_code(designer: str, device_code: int) -> Family | None:
    """The family of `designer`'s chips with this device code, if probectl knows it."""
    for family in FAMILIES:
        if family.designer == designer and device_code in family.lines:
            return family
    return None


def line_of(chip: str, family: Family | None = None) -> str | None:
    """The line prefix (`STM32G030`) of `chip`, from its family's lines, if it has one."""
    family = family or family_of(chip)
    if family is None:
        return None
    lower = chip.lower()
    for line in family.lines.values():
        for prefix in line.prefixes:
            if lower.startswith(prefix.lower()):
                return prefix
    return None


def candidates(
    family: Family, device_code: int, chip_names: Iterable[str], *, flash_kb: int | None, package: int | None
) -> list[str]:
    """The probe-rs chip names a chip with this device code, flash size and package code could be.

    Names start with one of the device code's line prefixes; when the family's names encode them, the flash size
    and the pin-count letter (for a package code the line's map has) must match too.
    """
    line = family.lines.get(device_code)
    if line is None:
        return []
    pins = line.pins.get(package) if package is not None else None
    found = []
    for name in chip_names:
        prefix = next((p for p in line.prefixes if name.lower().startswith(p.lower())), None)
        if prefix is None or name in line.excluded:
            continue
        if family.name_parts is not None:
            name_pins, name_flash = family.name_parts(name[len(prefix) :])
            if flash_kb is not None and name_flash is not None and name_flash != flash_kb:
                continue
            if pins is not None and name_pins is not None and name_pins != pins:
                continue
        found.append(name)
    return found
