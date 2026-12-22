"""Scanning the bench: attach on each free port, work out what the chip is and read its unique ID, and bring the
inventory up to date.

On CMSIS-DAP probes, probectl reads the chip itself (`dap`); on others, through probe-rs. A board whose device ID is
known is found again wherever it moved. Reading an RP2040 board's ID reboots it (`rp2040`), and the port's result says
so. A unique ID is only read where the chip, or at least its vendor, is known, and a port where probe-rs fails (no
permission, a busy probe) is reported as an error, never as empty. A chip whose debug port is locked is reported as
locked, and identified by its control access port where it has one. Anything else goes to an `identify` callback (the
CLI's prompts), or is reported as needing identification, with the probe-rs chip names it could be and a suggested board
name.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace

from probectl import rp2040
from probectl.bench import Bench
from probectl.chips import (
    FAMILIES,
    Family,
    candidates,
    core_name,
    family_by_code,
    family_named,
    family_of,
    line_of,
    targetid_designer,
    targetid_part,
)
from probectl.dap import Dap, DapError, DapUnavailable, NoTarget, Probed, probe_target
from probectl.errors import BenchError, NotPresent
from probectl.inventory import UNSET, Board, Probe, parse_port, port_lock
from probectl.locks import Busy, Holder, Locks, describe_holder, holder_info
from probectl.probe_rs import PERMISSION_HINT, Attach, ListedProbe, ProbeRsError, device_id_from_words


@dataclass(frozen=True)
class Identity:
    """What scan read about a chip, beyond its unique ID. Anything it couldn't read is None."""

    dpidr: int | None = None
    #: The chip's vendor, from its ROM table, else its TARGETID (or what probe-rs names).
    vendor: str | None = None
    #: The vendor ROM table's part number (on STM32, the device code: 0x466), else the TARGETID's.
    device_code: int | None = None
    #: The `chips` family the device code is in.
    family: str | None = None
    #: The lines the device code covers (STM32G03x/G04x), and their chip-name prefixes.
    line: str | None = None
    lines: tuple[str, ...] = ()
    flash_kb: int | None = None
    #: The package code, and its pin-count letter if the line's map has it.
    package: int | None = None
    pins: str | None = None
    #: The Cortex-M core, from CPUID.
    core: str | None = None
    #: Why the debug port looks locked, as the port's message says it, if it does.
    locked: str | None = None


@dataclass(frozen=True)
class Reading:
    """What attaching on a port gave: whether a target answered, what it is, and its unique ID if read."""

    attach: Attach
    identity: Identity
    device_id: str | None = None
    #: The chip name the ID was read as (a family without device codes).
    read_as: str | None = None
    #: Whether reading the ID rebooted the chip.
    rebooted: bool = False
    #: Why the chip may be left held after reading its ID, if it may be.
    warning: str | None = None


@dataclass(frozen=True)
class Found:
    """What scan found on one port."""

    probe: Probe
    port: int
    selector: str
    attach: Attach
    #: Best guess at the probe-rs chip name: the detected one, else the recorded board's, else the family's.
    chip: str | None
    device_id: str | None
    #: The board the inventory says is on this port.
    recorded: Board | None
    identity: Identity = field(default_factory=Identity)
    #: The probe-rs chip names it could be, from what was read (filled in when it goes to identify).
    candidates: tuple[str, ...] = ()
    #: A name for it as a new board: its chip's line, lowercased, plus the next free number (`stm32g030-2`).
    suggested_name: str | None = None

    @property
    def port_name(self) -> str:
        """`swd4.0`."""
        return self.probe.port_name(self.port)


@dataclass(frozen=True)
class NewBoard:
    """Identify answer: the board is new; add it with these fields."""

    name: str
    chip: str
    description: str = ""
    spec: str | None = None
    tags: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ExistingBoard:
    """Identify answer: the board is this inventory board."""

    name: str


#: Asked about a port whose board isn't known: what's there, and the boards it could be (those with no device ID).
#: Returns None to skip the port.
Identify = Callable[[Found, list[Board]], NewBoard | ExistingBoard | None]
#: Asked about a probe on USB that isn't in the inventory: its selector and interfaces. Returns a name (and whether
#: it's manual) to add it, or None to leave it.
AddProbe = Callable[[str, list[ListedProbe]], tuple[str, bool] | None]


@dataclass(frozen=True)
class PortResult:
    """What scan did (or, with `dry_run`, would do) on one port."""

    port: str
    #: verified, moved, unverified, identify, identified, skipped, locked (a locked target, never identified), empty,
    #: no-answer, cleared, held, blocked, unreachable, error (the port couldn't be read: the board recorded there stays)
    outcome: str
    message: str
    board: str | None = None
    #: Whether the inventory changed (or would change, in a dry run).
    changes: bool = False
    #: What scan found, for a board left to identify (`identify`, `skipped`, `locked`).
    found: Found | None = None
    #: Why the target's debug port looks locked, if it does (`Identity.locked`).
    locked: str | None = None
    #: The spec of `board`, as the inventory has it after the scan.
    spec: str | None = None
    #: Whether scan rebooted the chip to read its device ID.
    rebooted: bool = False


@dataclass
class ScanReport:
    """Everything one scan found."""

    ports: list[PortResult] = field(default_factory=list)
    #: Declared probes that aren't on USB.
    absent: list[Probe] = field(default_factory=list)
    #: Probes on USB the inventory doesn't declare (and that weren't added), by selector.
    unknown: dict[str, list[ListedProbe]] = field(default_factory=dict)
    added: list[str] = field(default_factory=list)
    #: Declared probes whose port count scan grew (or would grow) to the interfaces probe-rs shows: (name, recorded
    #: count, new count).
    resized: list[tuple[str, int, int]] = field(default_factory=list)
    #: Why probe-rs couldn't list the probes (it isn't installed, say); nothing was scanned then.
    probe_rs_error: str | None = None
    #: Ports scanned another way than planned (no direct reads), and why.
    warnings: list[str] = field(default_factory=list)

    @property
    def needs_attention(self) -> list[PortResult]:
        """Return the ports that still need identifying, have a locked target, or a move that a held port blocked."""
        return [r for r in self.ports if r.outcome in ("identify", "locked", "blocked")]

    @property
    def errors(self) -> list[PortResult]:
        """Ports scan couldn't read (no permission, a busy probe, a probe-rs failure)."""
        return [r for r in self.ports if r.outcome == "error"]


def scan_targets(bench: Bench, only: Sequence[str]) -> list[tuple[Probe, int]]:
    """Return the probes and ports `scan(bench, only)` would go over, present or not.

    Raises `BenchError` if `only` names a probe the inventory doesn't have, or a port it doesn't have.
    """
    probes = bench.probes()
    if not only:
        return [(p, n) for p in probes for n in range(p.ports)]
    by_name = {p.name: p for p in probes}
    targets: list[tuple[Probe, int]] = []
    for text in only:
        name, port = parse_port(text)
        if name not in by_name:
            raise BenchError(f"no probe {name} in the inventory")
        probe = by_name[name]
        if port is None:
            targets += [(probe, n) for n in range(probe.ports)]
        elif 0 <= port < probe.ports:
            targets.append((probe, port))
        else:
            raise BenchError(f"probe {name} has ports 0-{probe.ports - 1}, not {port}")
    unique = {(probe.name, port): (probe, port) for probe, port in targets}
    return list(unique.values())


def _could_be(reading: Reading, recorded: Board) -> bool:
    """Whether the target that answered could be `recorded`.

    A device code or DPIDR read that differs from the recorded one rules it out, and the same device code is a match.
    Then the family goes by the detected chip, or the device code, or failing those, the vendors: a recorded chip in
    no family isn't a chip of a vendor whose families scan reads by vendor alone (Nordic).
    """
    attach, identity = reading.attach, reading.identity
    if None not in (recorded.dpidr, identity.dpidr) and recorded.dpidr != identity.dpidr:
        return False
    if None not in (recorded.device_code, identity.device_code):
        return recorded.device_code == identity.device_code
    family = family_of(recorded.chip)
    if attach.chip is not None:
        return family_of(attach.chip) == family
    if identity.family is not None:
        return family is not None and family.name == identity.family
    if not attach.designers:
        return True
    if family is not None:
        return family.designer in attach.designers
    return not any(f.designer in attach.designers and f.attach_chip for f in FAMILIES)


#: Reads a family's unique ID as one chip name of it. None when it can't be read.
ReadId = Callable[[Family, str], "str | None"]


def _read_id(
    detected: str | None, recorded: str | None, designers: Sequence[str], read: ReadId
) -> tuple[str | None, str | None]:
    """Read the unique ID of a chip whose device code didn't give its family. Returns the ID and the chip it was read
    as.

    Only families the chip is known to be in are tried: the detected chip's, then, of the vendors named in
    `designers`, the recorded chip's family and those with an `attach_chip`. With no detected chip and no vendor,
    nothing is read: another vendor's chip can have RAM where a Nordic chip has its device ID.
    """
    of_vendor = [recorded, *(f.attach_chip for f in FAMILIES)]
    candidates = [detected] + [c for c in of_vendor if (f := family_of(c)) is not None and f.designer in designers]
    tried: set[str] = set()
    for chip in candidates:
        family = family_of(chip)
        if chip is None or family is None or family.name in tried:
            continue
        tried.add(family.name)
        device_id = read(family, chip)
        if device_id:
            return device_id, chip
    return None, None


def _read_probe_rs(bench: Bench, selector: str, recorded: Board | None) -> Reading:
    """The path for probes probectl can't talk to: probe-rs detects the chip and reads its ID.

    Raises `ProbeRsError` if probe-rs fails some other way than nothing answering.
    """
    attach = bench.probe_rs.attach(selector)
    if not attach.answered:
        return Reading(attach, Identity())
    device_id, read_as = _read_id(
        attach.chip,
        recorded.chip if recorded else None,
        attach.designers,
        lambda _family, chip: bench.probe_rs.read_device_id(selector, chip),
    )
    vendor = attach.designers[0] if attach.designers else None
    return Reading(attach, Identity(vendor=vendor), device_id, read_as)


def _uid(d: Dap, family: Family) -> str | None:
    """Read a family's unique ID at its address. A family read by a routine is only read once its device code has
    identified the chip (`_family_reads`)."""
    if family.uid_address is None:
        return None
    try:
        return device_id_from_words(d.read_words(family.uid_address, family.uid_words))
    except DapError:
        return None


def _routine_uid(d: Dap, family: Family) -> Reading | None:
    """Read the unique ID of a chip of `family`, known by its device code, with the family's routine, if it has one:
    the device ID, whether the chip was rebooted, and a warning if it may be left held. `attach` and `identity` are
    left for the caller to fill in."""
    if family.uid_read == "rp2040-flash" and d.multidrop is not None:
        read = rp2040.read_flash_id(d, d.multidrop)
        warning = None
        if read.reboot_error is not None:
            warning = f"the RP2040 may be held in its bootrom; power-cycle it ({read.reboot_error})"
        return Reading(Attach(True, None, ""), Identity(), read.device_id, rebooted=True, warning=warning)
    return None


def _of_family(identity: Identity, family: Family) -> Identity:
    """`identity` as a chip of `family`, known by its device code: its family and line."""
    line = family.lines[identity.device_code] if identity.device_code is not None else None
    return replace(identity, family=family.name, line=line.name if line else None, lines=line.prefixes if line else ())


def _family_reads(d: Dap, family: Family, identity: Identity, designers: tuple[str, ...]) -> Reading:
    """Read what `family` (known by its device code) gives up: flash size, package and unique ID."""
    flash_kb = package = None
    try:
        if family.flash_kb is not None:
            flash_kb = d.read_at([family.flash_kb.address])[0] & family.flash_kb.mask
        if family.package is not None:
            package = d.read_at([family.package.address])[0] & family.package.mask
    except DapError:
        pass
    identity = _of_family(identity, family)
    line = family.lines[identity.device_code] if identity.device_code is not None else None
    identity = replace(
        identity,
        flash_kb=flash_kb,
        package=package,
        pins=line.pins.get(package) if line is not None and package is not None else None,
    )
    attach = Attach(True, None, "", designers)
    routine = _routine_uid(d, family)
    if routine is not None:
        return replace(routine, attach=attach, identity=identity)
    return Reading(attach, identity, _uid(d, family))


def _read_direct(bench: Bench, selector: str, recorded: Board | None) -> Reading:
    """Identify the chip on a CMSIS-DAP port with probectl's own reads, asking probe-rs only for a detected chip name
    (Nordic) when the device code doesn't give the family.

    A locked chip (AP 0 can't read memory) has nothing more read, through probe-rs either: what its control access
    port says, if anything, is all there is.

    Raises `DapUnavailable` if the port can't be opened for direct reads, or the probe fails before the DPIDR read.
    """
    with bench.open_dap(selector) as d:
        try:
            d.attach()
        except NoTarget:
            return Reading(Attach(False, None, "nothing answers"), Identity())
        except DapError as e:
            if d.dpidr is None:  # the probe failed before the target was asked: probe-rs may still get through
                raise DapUnavailable(str(e)) from None
            return Reading(Attach(True, None, str(e)), Identity(dpidr=d.dpidr))
        try:
            probed: Probed | None = probe_target(d)
        except DapError:
            probed = None
        identity = _identity(d.dpidr, probed)
        designers = probed.designers if probed else ()
        family = (
            family_by_code(identity.vendor, identity.device_code)
            if identity.vendor and identity.device_code is not None
            else None
        )
        if family is not None:
            if identity.locked is not None:
                return Reading(Attach(True, None, "", designers), _of_family(identity, family))
            return _family_reads(d, family, identity, designers)
        if identity.locked is not None:
            return Reading(Attach(True, None, "", designers), identity)
        # No device code to go by: the recorded board's family first, in this attach, if the vendor is its own.
        rf = family_of(recorded.chip) if recorded else None
        if rf is not None and rf.designer not in designers:
            rf = None
        device_id = None
        if rf is not None:
            device_id = _uid(d, rf)
            known = bench.inventory.board_with_device_id(device_id) if device_id else None
            if known is not None:
                return Reading(Attach(True, None, "", designers), identity, device_id, known.chip)
    try:
        detected = bench.probe_rs.detect(selector)
    except ProbeRsError:
        detected = None
    attach = Attach(True, detected, "", designers)
    if device_id is not None:
        assert recorded is not None
        return Reading(attach, identity, device_id, recorded.chip)

    def read(family: Family, _chip: str) -> str | None:
        if family is rf:
            return None  # already tried
        try:
            with bench.open_dap(selector) as again:
                again.attach()
                return _uid(again, family)
        except DapError:
            return None

    device_id, read_as = _read_id(detected, recorded.chip if recorded else None, designers, read)
    return Reading(attach, identity, device_id, read_as)


def _identity(dpidr: int | None, probed: Probed | None) -> Identity:
    if probed is None:
        return Identity(dpidr=dpidr)
    if probed.locked is not None:
        ctrl = probed.ctrl_ap
        locked = f"debug port most likely locked: {probed.locked}"
        if ctrl is None:
            return Identity(dpidr=dpidr, locked=locked)
        if ctrl.protected:
            locked = f"debug port locked ({ctrl.ctrl_ap.protection}); erase-all to unlock"
        return Identity(dpidr=dpidr, vendor=ctrl.ctrl_ap.designer, device_code=ctrl.part, locked=locked)
    table = probed.vendor_table
    vendor, device_code = (table.vendor, table.part) if table else (None, None)
    if table is None and probed.targetid is not None:  # a chip with only Arm's ROM table (RP2040)
        vendor = targetid_designer(probed.targetid)
        device_code = targetid_part(probed.targetid) if vendor else None
    return Identity(
        dpidr=dpidr,
        vendor=vendor,
        device_code=device_code,
        core=core_name(probed.cpuid) if probed.cpuid is not None else None,
    )


def _read(bench: Bench, selector: str, recorded: Board | None, report: ScanReport, port: str) -> Reading:
    if bench.direct(selector):
        try:
            reading = _read_direct(bench, selector, recorded)
        except DapUnavailable as e:
            report.warnings.append(f"{port}: no direct reads ({e}); used probe-rs")
        else:
            if reading.warning is not None:
                report.warnings.append(f"{port}: {reading.warning}")
            return reading
    return _read_probe_rs(bench, selector, recorded)


class _ChipNames:
    """probe-rs's chip names, listed the first time a scan needs them."""

    def __init__(self, bench: Bench, report: ScanReport) -> None:
        self.bench = bench
        self.report = report
        self.names: list[str] | None = None

    def __call__(self) -> list[str]:
        if self.names is None:
            try:
                self.names = self.bench.probe_rs.chip_list()
            except ProbeRsError as e:
                self.names = []
                self.report.warnings.append(f"no chip candidates ({e})")
        return self.names


def chip_candidates(identity: Identity, chip_names: Sequence[str]) -> tuple[str, ...]:
    """The chip names in `chip_names` a chip could be, from its device code, flash size and package."""
    if identity.vendor is None or identity.device_code is None:
        return ()
    family = family_by_code(identity.vendor, identity.device_code)
    if family is None:
        return ()
    return tuple(
        candidates(family, identity.device_code, chip_names, flash_kb=identity.flash_kb, package=identity.package)
    )


def suggest_name(chip: str | None, taken: Iterable[str]) -> str:
    """A board name for `chip`: its line (`stm32g030`), or the chip name up to any `_` (`nrf52833`), lowercased,
    plus the lowest number no board in `taken` has."""
    stem = (line_of(chip) or chip.split("_")[0]) if chip else "board"
    stem = stem.lower()
    names = set(taken)
    n = 1
    while f"{stem}-{n}" in names:
        n += 1
    return f"{stem}-{n}"


def scan(
    bench: Bench,
    only: Sequence[str] = (),
    *,
    identify: Identify | None = None,
    add_probe: AddProbe | None = None,
    dry_run: bool = False,
    clear_empty: bool = False,
    holder: Holder | None = None,
    progress: Callable[[PortResult], None] | None = None,
) -> ScanReport:
    """Scan the ports of every declared, present probe (or just `only`: `swd4`, `swd4.2`) and fix the inventory.

    A probe that shows more interfaces than it has ports gets the extra ports first. Ports someone holds are skipped.
    With `dry_run`, nothing changes and `identify` / `add_probe` aren't called.
    `progress` is called with each port's result, held ports included, as soon as the port is done; a port that
    reported no answer may end up as `empty` in the report, once scan finds its board elsewhere.
    """
    who = holder or holder_info(purpose="probectl scan")
    report = ScanReport()
    listed = bench.listed(refresh=True)
    if bench.probe_rs_error:
        report.probe_rs_error = bench.probe_rs_error
        return report
    declared = {p.selector.lower() for p in bench.probes()}
    for entry in listed:
        if entry.selector.base.lower() not in declared:
            report.unknown.setdefault(entry.selector.base, []).append(entry)
    if not only and add_probe is not None and not dry_run:
        for base, entries in list(report.unknown.items()):
            answer = add_probe(base, entries)
            if answer is None:
                continue
            name, manual = answer
            try:
                bench.inventory.add_probe(name, base, ports=_port_count(entries), manual=manual)
            except BenchError as e:
                report.warnings.append(f"didn't add probe {base}: {e}")
                continue
            report.added.append(name)
            del report.unknown[base]
    _grow_probes(bench, only, dry_run, report)

    chip_names = _ChipNames(bench, report)
    absent: set[str] = set()
    for probe, port in scan_targets(bench, only):
        if probe.name in absent:
            continue
        if not bench.is_present(probe):
            absent.add(probe.name)
            report.absent.append(probe)
            continue
        locks = Locks(bench.locks_dir)
        try:
            locks.acquire([port_lock(probe.name, port)], who)
        except Busy as e:
            holder_text = describe_holder(e.holders[0][1] if e.holders else None)
            report.ports.append(PortResult(probe.port_name(port), "held", f"in use by {holder_text}"))
        else:
            try:
                report.ports.append(
                    _scan_port(bench, locks, probe, port, identify, dry_run, clear_empty, who, report, chip_names)
                )
            finally:
                locks.release()
        if progress is not None:
            progress(report.ports[-1])
    _settle_moves(report, bench)
    specs = {b.name: b.spec for b in bench.boards()}
    report.ports = [replace(r, spec=specs.get(r.board)) if r.board else r for r in report.ports]
    return report


def _port_count(entries: Sequence[ListedProbe]) -> int:
    """Return the port count for a probe that probe-rs lists with `entries` as its interfaces."""
    return max(len(entries), 1)


def _grow_probes(bench: Bench, only: Sequence[str], dry_run: bool, report: ScanReport) -> None:
    """Raise the port count of each present probe in scope to the interfaces probe-rs shows, and add it to
    `report.resized`. A count never shrinks: a probe can enumerate partly. With `dry_run`, only report it."""
    names = {parse_port(text)[0] for text in only}
    for probe in bench.probes():
        if names and probe.name not in names:
            continue
        entries = bench.interfaces(probe)
        count = _port_count(entries)
        if not entries or count <= probe.ports:
            continue
        if not dry_run:
            bench.inventory.set_probe(probe.name, ports=count)
        report.resized.append((probe.name, probe.ports, count))


def _named(board: Board) -> str:
    """The board's name with its spec, as scan's messages name it: `nrf52833-3 (alti5_1)`."""
    return f"{board.name} ({board.spec})" if board.spec else board.name


def _settle_moves(report: ScanReport, bench: Bench) -> None:
    """A board recorded on a silent port that scan then found elsewhere: say so, instead of "no answer"."""
    moved = {r.board: r.port for r in report.ports if r.outcome in ("moved", "identified") and r.board}
    for i, r in enumerate(report.ports):
        if r.outcome == "no-answer" and r.board in moved:
            board = _named(bench.inventory.board(r.board))
            report.ports[i] = PortResult(r.port, "empty", f"nothing answers; {board} is on {moved[r.board]} now")


def _scan_port(
    bench: Bench,
    locks: Locks,
    probe: Probe,
    port: int,
    identify: Identify | None,
    dry_run: bool,
    clear_empty: bool,
    holder: Holder,
    report: ScanReport,
    chip_names: Callable[[], list[str]],
) -> PortResult:
    name = probe.port_name(port)
    inv = bench.inventory
    try:
        selector = bench.port_selector(probe, port, refresh=False)
    except NotPresent as e:
        return PortResult(name, "unreachable", str(e))
    recorded = inv.board_at(probe.name, port)
    kept = f"; {_named(recorded)} is recorded here" if recorded else ""
    board = recorded.name if recorded else None
    if bench.inaccessible(selector):
        return PortResult(name, "error", f"no permission to open the probe: {PERMISSION_HINT}{kept}", board)
    try:
        reading = _read(bench, selector, recorded, report, name)
    except ProbeRsError as e:
        return PortResult(name, "error", f"{e}{kept}", board)
    result = _settle_port(
        bench, locks, probe, port, selector, recorded, reading, identify, dry_run, clear_empty, holder, chip_names
    )
    if reading.rebooted:
        result = replace(result, message=f"{result.message}; rebooted to read its flash ID", rebooted=True)
    return result


def _settle_port(
    bench: Bench,
    locks: Locks,
    probe: Probe,
    port: int,
    selector: str,
    recorded: Board | None,
    reading: Reading,
    identify: Identify | None,
    dry_run: bool,
    clear_empty: bool,
    holder: Holder,
    chip_names: Callable[[], list[str]],
) -> PortResult:
    name = probe.port_name(port)
    inv = bench.inventory
    attach = reading.attach
    if not attach.answered:
        if recorded is None:
            return PortResult(name, "empty", "nothing answers")
        if clear_empty:
            if not dry_run:
                bench.unplace(recorded.name, locks=locks, holder=holder)
            verb = "would unplace" if dry_run else "unplaced"
            return PortResult(name, "cleared", f"nothing answers; {verb} {_named(recorded)}", recorded.name, True)
        return PortResult(name, "no-answer", f"nothing answers, but {_named(recorded)} is recorded here", recorded.name)

    device_id, read_as = reading.device_id, reading.read_as
    same = recorded is not None and _could_be(reading, recorded)
    chip = attach.chip
    if chip is None and recorded is not None and same:
        chip = recorded.chip if read_as is None or family_of(recorded.chip) == family_of(read_as) else None
    chip = chip or read_as
    found = Found(probe, port, selector, attach, chip, device_id, recorded, reading.identity)

    if device_id is not None:
        known = inv.board_with_device_id(device_id)
        if known is not None:
            here = known.placement is not None and (known.placement.probe, known.placement.port) == (probe.name, port)
            if here:
                if not dry_run:
                    inv.mark_verified(known.name)
                    _fill_in(bench, known, reading.identity)
                return PortResult(name, "verified", f"{_named(known)}, device ID {device_id}", known.name)
            return _move(bench, locks, found, known, dry_run, holder)
    elif recorded is not None and same:
        locked = reading.identity.locked
        family = family_of(chip) or family_named(reading.identity.family)
        why = locked or (
            f"{family.name} has no device ID"
            if family and family.uid_kind is None
            else "device ID unreadable"
            if family
            else f"can't read a {chip or 'unknown chip'}'s device ID"
        )
        return PortResult(name, "unverified", f"{_named(recorded)}, unverified ({why})", recorded.name, locked=locked)

    return _identify(bench, locks, found, identify, dry_run, holder, chip_names)


def describe_chip(found: Found) -> list[str]:
    """What scan read of the chip on a port, as phrases: the chip probe-rs detected, or else `STMicroelectronics
    STM32G03x/G04x`, `Cortex-M0+`, `64 KB flash`, `48 pins` (or the pin-count letter); then the device ID.

    A chip that only comes from the inventory (the recorded board's) isn't shown as read. A locked chip has why it
    looks locked in place of the device ID.
    """
    ident = found.identity
    family = family_named(ident.family) or family_of(found.chip)
    no_id = "no device ID" if family is not None and family.uid_kind is None else "device ID unreadable"
    device = f"device ID {found.device_id}" if found.device_id else ident.locked or no_id
    if found.chip and not chip_is_recorded(found):
        return [found.chip, device]
    if ident.line:
        parts = [f"{ident.vendor} {ident.line}"]
    else:
        vendors = ", ".join(found.attach.designers) or ident.vendor or ""
        what = f"unknown {vendors} chip" if vendors else "unknown chip"
        if ident.device_code is not None:
            what += f", device code {ident.device_code:#05x}"
        parts = [what]
    if ident.core:
        parts.append(ident.core)
    if ident.flash_kb is not None:
        parts.append(f"{ident.flash_kb} KB flash")
    if ident.pins is not None:
        count = PIN_COUNTS.get(ident.pins)
        parts.append(f"{count} pins" if count else f"package {ident.pins}")
    parts.append(device)
    return parts


#: Pin counts of STM32 pin-count letters.
PIN_COUNTS = {
    "J": 8,
    "F": 20,
    "E": 25,
    "G": 28,
    "K": 32,
    "T": 36,
    "S": 44,
    "C": 48,
    "R": 64,
    "M": 81,
    "V": 100,
    "Q": 132,
    "Z": 144,
    "A": 169,
    "I": 176,
    "B": 208,
    "N": 216,
}


def chip_is_recorded(found: Found) -> bool:
    """Whether `found.chip` is the recorded board's chip rather than one probe-rs detected."""
    return (
        found.chip is not None
        and found.chip != found.attach.chip
        and found.recorded is not None
        and found.chip == found.recorded.chip
    )


def _describe(found: Found) -> str:
    return ", ".join(describe_chip(found))


def _fill_in(bench: Bench, board: Board, identity: Identity) -> None:
    """Record what scan read on `board` where the inventory has nothing yet. A recorded value is never replaced."""

    def new(recorded: int | None, read: int | None) -> int | None:
        return read if recorded is None and read is not None else UNSET

    dpidr = new(board.dpidr, identity.dpidr)
    device_code = new(board.device_code, identity.device_code)
    flash_kb = new(board.flash_kb, identity.flash_kb)
    if any(v is not UNSET for v in (dpidr, device_code, flash_kb)):
        bench.inventory.set_board(board.name, dpidr=dpidr, device_code=device_code, flash_kb=flash_kb)


def _move(bench: Bench, locks: Locks, found: Found, known: Board, dry_run: bool, holder: Holder) -> PortResult:
    origin = f"from {known.placement.port_name}" if known.placement else "from the drawer"
    displaced = f", unplacing {_named(found.recorded)}" if found.recorded and found.recorded.name != known.name else ""
    if dry_run:
        return PortResult(
            found.port_name, "moved", f"would move {_named(known)} here {origin}{displaced}", known.name, True
        )
    try:
        bench.place(known.name, found.probe.name, found.port, locks=locks, holder=holder, verified=True)
        _fill_in(bench, known, found.identity)
    except Busy as e:
        return PortResult(
            found.port_name, "blocked", f"{_named(known)} is here, but can't move it {origin}: {e}", known.name
        )
    return PortResult(found.port_name, "moved", f"moved {_named(known)} here {origin}{displaced}", known.name, True)


def _could_be_board(board: Board, identity: Identity) -> bool:
    """Whether an inventory board could be the chip read: its recorded device code and DPIDR don't differ."""
    if None not in (board.dpidr, identity.dpidr) and board.dpidr != identity.dpidr:
        return False
    return None in (board.device_code, identity.device_code) or board.device_code == identity.device_code


def board_candidates(bench: Bench, found: Found) -> list[Board]:
    """Return the inventory boards the target in `found` could be, as identify offers them: boards with no device ID
    whose recorded DPIDR and device code don't differ from what was read, the board recorded on the port first, then
    those of the family read."""
    ident = found.identity
    recorded_name = found.recorded.name if found.recorded else None

    def order(b: Board) -> tuple[bool, bool]:
        family = family_of(b.chip)
        other_family = ident.family is not None and (family is None or family.name != ident.family)
        return b.name != recorded_name, other_family

    boards = [b for b in bench.inventory.boards() if b.device_id is None and _could_be_board(b, ident)]
    return sorted(boards, key=order)


#: How many chip candidates a scan message names before "and N more".
SHOWN_CANDIDATES = 6


def _could_be_text(names: Sequence[str]) -> str:
    if not names:
        return ""
    shown = ", ".join(names[:SHOWN_CANDIDATES])
    more = len(names) - SHOWN_CANDIDATES
    return f"; could be {shown}" + (f" and {more} more" if more > 0 else "")


def _identify(
    bench: Bench,
    locks: Locks,
    found: Found,
    identify: Identify | None,
    dry_run: bool,
    holder: Holder,
    chip_names: Callable[[], list[str]],
) -> PortResult:
    inv = bench.inventory
    ident = found.identity
    chips = chip_candidates(ident, chip_names()) if ident.device_code is not None and ident.lines else ()
    if found.chip is None and len(chips) == 1:  # what was read leaves one chip name (nRF54L15)
        found = replace(found, chip=chips[0])
    default_chip = found.chip or (chips[0] if chips else None)
    found = replace(found, candidates=chips, suggested_name=suggest_name(default_chip, (b.name for b in inv.boards())))
    what = _describe(found)
    could = _could_be_text(chips)
    recorded = f"; {_named(found.recorded)} is recorded here" if found.recorded else ""
    locked = ident.locked
    if locked is not None:  # the device ID can't be read, so the board can't be told apart: never identify it
        return PortResult(
            found.port_name, "locked", f"unknown board: {what}{could}{recorded}", None, False, found, locked
        )
    if dry_run or identify is None:
        return PortResult(
            found.port_name, "identify", f"unknown board: {what}{could}{recorded}", None, True, found, locked
        )
    candidates = board_candidates(bench, found)
    answer = identify(found, candidates)
    if answer is None:
        return PortResult(found.port_name, "skipped", f"skipped: {what}", found=found, locked=locked)
    try:
        if isinstance(answer, NewBoard):
            ident = found.identity
            inv.add_board(
                answer.name,
                answer.chip,
                device_id=found.device_id,
                description=answer.description,
                spec=answer.spec,
                tags=answer.tags,
                dpidr=ident.dpidr,
                device_code=ident.device_code,
                flash_kb=ident.flash_kb,
            )
            board = answer.name
            verb = "added new board"
        else:
            board = answer.name
            if found.device_id is not None:
                inv.set_board(board, device_id=found.device_id)
            _fill_in(bench, inv.board(board), found.identity)
            verb = "identified"
        bench.place(
            board, found.probe.name, found.port, locks=locks, holder=holder, verified=found.device_id is not None
        )
    except BenchError as e:
        return PortResult(found.port_name, "blocked", f"couldn't record it: {e}", locked=locked)
    return PortResult(
        found.port_name, "identified", f"{verb} {_named(inv.board(board))}: {what}", board, True, locked=locked
    )
