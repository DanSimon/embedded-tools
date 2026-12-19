"""`Bench`: the inventory plus leases. Finding hardware by spec and tags, leasing it, resolving its selector, and
reading a board's device ID (directly on CMSIS-DAP ports, else through probe-rs)."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

from probectl import dap
from probectl.chips import family_of
from probectl.errors import BenchError, NotFound, NotPresent
from probectl.inventory import Board, Inventory, Probe, port_lock, port_name
from probectl.locks import Holder, Locks, OnWait, Pool, holder_info
from probectl.paths import lock_dir
from probectl.probe_rs import ListedProbe, ProbeRs, ProbeRsError, device_id_from_words

R = TypeVar("R")


def _tagged(tags: frozenset[str]) -> str:
    """` tagged a, b`, or nothing for no tags."""
    return f" tagged {', '.join(sorted(tags))}" if tags else ""


@dataclass(frozen=True)
class MatchTarget:
    """Any free board with the spec `spec` (when given) and every tag in `tags`, on a non-manual probe that's present.

    Raises `ValueError` if it names neither a spec nor a tag.
    """

    spec: str | None = None
    tags: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "tags", frozenset(self.tags))
        if self.spec is None and not self.tags:
            raise ValueError("MatchTarget needs a spec, tags or both")

    def __str__(self) -> str:
        return f"{self.spec + ' ' if self.spec else ''}board{_tagged(self.tags)}"


@dataclass(frozen=True)
class ProbeTagTarget:
    """Any free probe (all its ports) with every tag in `tags`, that's present and not manual.

    Raises `ValueError` if `tags` is empty.
    """

    tags: frozenset[str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "tags", frozenset(self.tags))
        if not self.tags:
            raise ValueError("ProbeTagTarget needs at least one tag")

    def __str__(self) -> str:
        return f"probe{_tagged(self.tags)}"


@dataclass(frozen=True)
class BoardTarget:
    """The board called `name`, wherever it's placed, whatever its spec and tags."""

    name: str

    def __str__(self) -> str:
        return f"board {self.name}"


@dataclass(frozen=True)
class ProbeTarget:
    """The probe called `name`: one port, or every port when `port` is None."""

    name: str
    port: int | None = None

    def __str__(self) -> str:
        return f"port {port_name(self.name, self.port)}" if self.port is not None else f"probe {self.name}"


@dataclass(frozen=True)
class AnyBoardTarget:
    """Any free board among `boards`, in preference order, on a non-manual probe that's present.

    `what` says why these boards (a board spec need, say), for messages. It is part of the target's identity: two
    targets naming the same boards for different reasons are two pools, and get a board each.
    """

    boards: tuple[str, ...]
    what: str = ""

    def __str__(self) -> str:
        return f"{self.what or ', '.join(self.boards)} board"


#: Something to lease: a target, or a plain lock name (`rig/nrf52833`).
Target = MatchTarget | ProbeTagTarget | AnyBoardTarget | BoardTarget | ProbeTarget
Resource = Target | str


@dataclass
class Pick:
    """What a lease got for one target: the probe, and the port and board for a board or port target."""

    probe: Probe
    port: int | None
    board: Board | None
    #: Boards placed on the probe, by port (for a probe target), as they were when the lease was taken.
    boards: dict[int, Board] = field(default_factory=dict)
    _bench: Bench | None = field(default=None, repr=False)
    _selector: str | None = field(default=None, repr=False)

    @property
    def selector(self) -> str:
        """The probe-rs selector for the leased port (or the probe's own, for a whole-probe lease).

        Resolved from `probe-rs list` the first time it's read. Raises `NotPresent` if the probe isn't on USB.
        """
        if self._selector is None:
            if self.port is None or self._bench is None:
                self._selector = self.probe.selector
            else:
                self._selector = self._bench.port_selector(self.probe, self.port)
        return self._selector

    @property
    def locks(self) -> frozenset[str]:
        """The port locks a lease of this pick holds: its port's, or every port of the probe for a whole probe."""
        if self.port is not None:
            return frozenset({port_lock(self.probe.name, self.port)})
        return frozenset(port_lock(self.probe.name, n) for n in range(self.probe.ports))

    def to_dict(self) -> dict[str, object]:
        """The pick by names, as JSON can carry it to another process; `Bench.pick_from` rebuilds it there."""
        return {
            "probe": self.probe.name,
            "port": self.port,
            "board": self.board.name if self.board is not None else None,
            "boards": {str(port): board.name for port, board in self.boards.items()},
        }

    def env(self) -> dict[str, str]:
        """Environment variables for a command run under this pick (`probectl run`)."""
        env = {"PROBECTL_PROBE": self.probe.name}
        if self.port is not None:
            env["PROBE_RS_PROBE"] = self.selector
            env["PROBECTL_PORT"] = self.probe.port_name(self.port)
        if self.board is not None:
            env["PROBECTL_BOARD"] = self.board.name
            env["PROBECTL_CHIP"] = self.board.chip
        return env


@dataclass(frozen=True)
class Option:
    """One candidate of a pool target: its key (a board or probe name), the locks it takes, and what it gives."""

    key: str
    locks: frozenset[str]
    pick: Pick


class Lease:
    """Held locks, and what each target got. Release it (or use it as a context manager) when done.

    A process using hardware under another process's lease gets one with picks and an empty `Locks()`.
    """

    def __init__(self, locks: Locks, picks: dict[Target, Pick]) -> None:
        self.locks = locks
        self.picks = picks

    @property
    def names(self) -> list[str]:
        """The lock names held."""
        return self.locks.held

    def pick(self, target: Target | None = None) -> Pick:
        """What `target` got. With one target, it can be left out."""
        if target is None:
            if len(self.picks) != 1:
                raise ValueError("this lease has several targets: name one")
            return next(iter(self.picks.values()))
        return self.picks[target]

    @property
    def board(self) -> Board | None:
        """The leased board, for a lease with one target."""
        return self.pick().board

    @property
    def probe(self) -> Probe:
        """The leased probe, for a lease with one target."""
        return self.pick().probe

    @property
    def selector(self) -> str:
        """The leased port's selector, for a lease with one target."""
        return self.pick().selector

    def release(self) -> None:
        """Release every lock."""
        self.locks.release()

    def __enter__(self) -> Lease:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


class Bench:
    """The machine's bench: its inventory, the leases on it, and the probes probe-rs sees."""

    def __init__(self, inventory: Inventory, *, locks_dir: Path | None = None, probe_rs: ProbeRs | None = None) -> None:
        self.inventory = inventory
        self.locks_dir = locks_dir or lock_dir()
        self.probe_rs = probe_rs or ProbeRs()
        self._listed: list[ListedProbe] | None = None
        #: Why the last `probe-rs list` failed (probe-rs not installed, say), or None if it worked.
        self.probe_rs_error: str | None = None

    @classmethod
    def open(cls, path: Path | None = None, *, create: bool = True, probe_rs: ProbeRs | None = None) -> Bench:
        """Open the machine's inventory (creating or upgrading it). With `create=False`, a missing one reads as empty."""
        return cls(Inventory(path, create=create), probe_rs=probe_rs)

    def close(self) -> None:
        """Close the inventory."""
        self.inventory.close()

    # Lookups

    def probes(self) -> list[Probe]:
        """Every probe in the inventory."""
        return self.inventory.probes()

    def boards(self) -> list[Board]:
        """Every board in the inventory, placed or not."""
        return self.inventory.boards()

    def find_boards(self, spec: str | None = None, tags: Iterable[str] = ()) -> list[Board]:
        """Placed boards on non-manual probes with the spec `spec` (when given) and every tag. Touches no hardware."""
        return self.inventory.find_boards(spec, tags)

    def find_probes(self, tags: Iterable[str]) -> list[Probe]:
        """Non-manual probes with every tag in `tags`. Touches no hardware."""
        return self.inventory.find_probes(tags)

    def listed(self, *, refresh: bool = False) -> list[ListedProbe]:
        """What `probe-rs list` shows (cached on this `Bench` until `refresh`).

        Empty if probe-rs can't list probes (it isn't installed, say); `probe_rs_error` then says why.
        """
        if self._listed is None or refresh:
            try:
                self._listed = self.probe_rs.list_probes()
                self.probe_rs_error = None
            except ProbeRsError as e:
                self._listed = []
                self.probe_rs_error = str(e)
        return self._listed

    def not_listed_reason(self) -> str:
        """Why a declared probe isn't in the listing: probe-rs's error if listing failed, else that it's not on USB."""
        return self.probe_rs_error or "not on USB"

    def interfaces(self, probe: Probe, *, refresh: bool = False) -> list[ListedProbe]:
        """The interfaces of `probe` that probe-rs shows."""
        base = probe.selector.lower()
        return [e for e in self.listed(refresh=refresh) if e.selector.base.lower() == base]

    def is_present(self, probe: Probe, *, refresh: bool = False) -> bool:
        """Whether `probe` is on USB."""
        return bool(self.interfaces(probe, refresh=refresh))

    def available(self, target: Target) -> bool:
        """Whether this machine has hardware for `target`, on a probe that's present, held or not."""
        if isinstance(target, BoardTarget):
            placement = self.inventory.board(target.name).placement
            return placement is not None and self.is_present(self.inventory.probe(placement.probe))
        if isinstance(target, ProbeTarget):
            return self.is_present(self.inventory.probe(target.name))
        try:
            return bool(self.options(target))
        except (NotFound, NotPresent):
            return False

    def port_selector(self, probe: Probe, port: int, *, refresh: bool = True) -> str:
        """Resolve the probe-rs selector of `probe` port `port` from `probe-rs list`."""
        entries = self.interfaces(probe, refresh=refresh)
        if not entries:
            if self.probe_rs_error:
                raise NotPresent(f"can't find probe {probe.name} ({probe.selector}): {self.probe_rs_error}")
            raise NotPresent(f"probe {probe.name} ({probe.selector}) isn't on USB")
        by_iface = {e.selector.interface: e for e in entries}
        if port in by_iface:
            return str(by_iface[port].selector)
        if len(entries) == 1:
            if port == 0:
                return str(entries[0].selector)
            raise NotPresent(f"probe {probe.name} shows one interface; port {probe.port_name(port)} isn't reachable")
        shown = ", ".join(str(i) for i in sorted(i for i in by_iface if i is not None))
        raise NotPresent(f"probe {probe.name} shows interfaces {shown}; port {probe.port_name(port)} isn't one of them")

    def port_kind(self, selector: str) -> str | None:
        """The kind of probe (`CMSIS-DAP`, `J-Link`...) `probe-rs list` shows at `selector`, if it shows it."""
        for entry in self.listed():
            if str(entry.selector).lower() == selector.lower():
                return entry.kind
        return None

    def inaccessible(self, selector: str) -> bool:
        """Whether `probe-rs list` shows the port at `selector` as inaccessible: this user can't open its probe."""
        return any(e.inaccessible for e in self.listed() if str(e.selector).lower() == selector.lower())

    def direct(self, selector: str) -> bool:
        """Whether probectl reads the port at `selector` itself (a CMSIS-DAP probe), rather than through probe-rs."""
        return self.port_kind(selector) == "CMSIS-DAP"

    def open_dap(self, selector: str) -> dap.Dap:
        """Open the CMSIS-DAP port at `selector` for direct reads. Raises `dap.DapUnavailable` if it can't."""
        return dap.Dap(dap.open_usb(selector))

    def read_device_id(self, selector: str, chip: str) -> str | None:
        """Read the unique ID of the chip on `selector` (a `chip`), directly or through probe-rs. None if unreadable.

        Only an ID at an address is read, which leaves the chip undisturbed: a family whose ID is read by a routine
        (the RP2040's, which reboots it) gives None. The caller holds the port's lease.
        """
        family = family_of(chip)
        if family is None or family.uid_kind != "address" or family.uid_address is None:
            return None
        if not self.direct(selector):
            return self.probe_rs.read_device_id(selector, chip)
        try:
            with self.open_dap(selector) as d:
                d.attach()
                return device_id_from_words(d.read_words(family.uid_address, family.uid_words))
        except dap.DapUnavailable:
            return self.probe_rs.read_device_id(selector, chip)
        except dap.DapError:
            return None

    def status(self) -> list[tuple[str, Holder | None]]:
        """Every held lock on this machine, with its holder."""
        return Locks(self.locks_dir).status()

    # Leases

    def lease(
        self,
        targets: Iterable[Resource],
        holder: Holder,
        *,
        wait: bool = False,
        on_wait: OnWait | None = None,
    ) -> Lease:
        """Lease every target in one pass: fixed locks first (sorted), then one free option per pool.

        Equal targets are one pool, and get one pick (`AnyBoardTarget`s are equal when their boards and `what` are).
        Board pools (by spec, tags or board list) get boards of their own, and so do probe pools (by tags) probes of
        their own, but a probe pool and a board pool can share a port, as can pools and named targets.

        Raises `Busy` (without `wait`), `NotFound` (no such entry, or no candidates), `NotPresent` (no candidate
        is on USB), or `Overlap` (too few boards, or probes, for the pools between them).
        """
        wanted = list(dict.fromkeys(targets))
        while True:
            fixed: set[str] = set()
            pools: list[Pool] = []
            fixed_picks: dict[Target, Pick] = {}
            pool_of: dict[str, tuple[Target, dict[str, Pick]]] = {}
            refreshed = False
            for target in wanted:
                if isinstance(target, str):
                    fixed.add(target)
                elif isinstance(target, BoardTarget):
                    board = self.inventory.board(target.name)
                    if board.placement is None:
                        raise BenchError(f"board {board.name} isn't placed on a probe")
                    probe = self.inventory.probe(board.placement.probe)
                    fixed.add(board.placement.lock)
                    fixed_picks[target] = Pick(probe, board.placement.port, board, _bench=self)
                elif isinstance(target, ProbeTarget):
                    probe = self.inventory.probe(target.name)
                    if target.port is None:
                        fixed |= {port_lock(probe.name, n) for n in range(probe.ports)}
                        fixed_picks[target] = Pick(probe, None, None, self.boards_on(probe), _bench=self)
                    else:
                        if not 0 <= target.port < probe.ports:
                            raise BenchError(f"probe {probe.name} has ports 0-{probe.ports - 1}, not {target.port}")
                        fixed.add(port_lock(probe.name, target.port))
                        board_here = self.inventory.board_at(probe.name, target.port)
                        fixed_picks[target] = Pick(probe, target.port, board_here, _bench=self)
                else:
                    if not refreshed:
                        self.listed(refresh=True)
                        refreshed = True
                    label = str(target)
                    if label in pool_of:  # two pools that read alike (same `what`, other boards): keep both
                        label = f"{label} ({len(pools) + 1})"
                    options = self.options(target)
                    group = "probe" if isinstance(target, ProbeTagTarget) else "board"
                    pools.append(Pool(label, tuple((o.key, o.locks) for o in options), group))
                    pool_of[label] = (target, {o.key: o.pick for o in options})
            locks = Locks(self.locks_dir)
            chosen = locks.acquire(fixed, holder, pools=pools, wait=wait, on_wait=on_wait)
            picks = dict(fixed_picks)
            for label, key in chosen.items():
                target, by_key = pool_of[label]
                picks[target] = by_key[key]
            if self._still_placed(picks):
                ordered = {t: picks[t] for t in wanted if not isinstance(t, str)}
                return Lease(locks, ordered)
            locks.release()  # a board moved between lookup and lock: look again

    def pick_from(self, data: Mapping[str, object]) -> Pick:
        """Rebuild a pick from `Pick.to_dict`'s output, looking its probe and boards up in this inventory.

        Takes no lock: the caller uses the hardware under a lease another process holds.
        """
        probe = self.inventory.probe(str(data["probe"]))
        port = data.get("port")
        board = data.get("board")
        boards = data.get("boards") or {}
        assert port is None or isinstance(port, int)
        assert isinstance(boards, Mapping)
        return Pick(
            probe,
            port,
            self.inventory.board(str(board)) if board is not None else None,
            {int(n): self.inventory.board(str(name)) for n, name in boards.items()},
            _bench=self,
        )

    def boards_on(self, probe: Probe) -> dict[int, Board]:
        """The boards placed on `probe`, by port."""
        return {
            b.placement.port: b for b in self.boards() if b.placement is not None and b.placement.probe == probe.name
        }

    def options(self, target: Target) -> list[Option]:
        """The candidates a lease of the pool `target` picks from: each present board (or probe), with its locks.

        Uses the cached `probe-rs list`. Raises `NotFound` (nothing matches, or no listed board is placed) or
        `NotPresent` (no candidate is on USB), as a lease would. Touches no hardware and takes no lock.
        """
        options: list[Option] = []
        if isinstance(target, MatchTarget):
            matching = self.find_boards(target.spec, target.tags)
            if not matching:
                raise NotFound(f"no {target} is placed on a non-manual probe")
            options = self._board_options(matching, str(target))
        elif isinstance(target, AnyBoardTarget):
            what = f"{target.what} " if target.what else ""
            if not target.boards:
                raise NotFound(f"no {what}board to pick from")
            manual = {p.name for p in self.probes() if p.manual}
            by_name = {b.name: b for b in self.boards()}
            placed = [
                by_name[name]
                for name in dict.fromkeys(target.boards)
                if name in by_name and (p := by_name[name].placement) is not None and p.probe not in manual
            ]
            if not placed:
                raise NotFound(f"no {what}board ({', '.join(target.boards)}) is placed on a non-manual probe")
            options = self._board_options(placed, f"{what}board")
        elif isinstance(target, ProbeTagTarget):
            tagged = self.find_probes(target.tags)
            if not tagged:
                raise NotFound(f"no {target} that isn't manual")
            for probe in tagged:
                if self.is_present(probe):
                    ports = frozenset(port_lock(probe.name, n) for n in range(probe.ports))
                    options.append(
                        Option(probe.name, ports, Pick(probe, None, None, self.boards_on(probe), _bench=self))
                    )
            if not options:
                shown = ", ".join(f"{p.name} ({p.selector})" for p in tagged)
                if self.probe_rs_error:
                    raise NotPresent(f"can't find any {target} ({shown}): {self.probe_rs_error}")
                raise NotPresent(f"no {target} is on USB: {shown}")
        else:
            raise TypeError(f"not a pool target: {target!r}")
        return options

    def _board_options(self, boards: list[Board], what: str) -> list[Option]:
        """The options for placed `boards` whose probe is on USB, in the given order; `NotPresent` if none is.

        `what` names the kind of board in the message (`nrf54l15dk board tagged ci`).
        """
        probes = {p.name: p for p in self.probes()}
        options: list[Option] = []
        for board in boards:
            assert board.placement is not None
            probe = probes[board.placement.probe]
            if self.is_present(probe):
                pick = Pick(probe, board.placement.port, board, _bench=self)
                options.append(Option(board.name, frozenset({board.placement.lock}), pick))
        if not options:
            names = ", ".join(f"{b.name} ({b.placement.port_name})" for b in boards if b.placement)
            if self.probe_rs_error:
                raise NotPresent(f"can't find any {what} ({names}): {self.probe_rs_error}")
            raise NotPresent(f"no {what} is on a probe that's on USB: {names}")
        return options

    def holder_of(self, name: str) -> Holder | None:
        """Who holds the lock `name` right now, or None if it's free. Takes no lock."""
        return Locks(self.locks_dir).holder_of(name)

    def blockers(self, resource: Resource) -> list[tuple[str, Holder | None]]:
        """The held locks that would stop a lease of `resource` right now, with their holders; empty if it's free.

        A pool target is blocked only when every candidate is: then each candidate's first held lock is listed.
        A target with no candidate on USB isn't blocked (leasing it fails for that reason instead). Takes no lock.
        """
        if isinstance(resource, str):
            names = [resource]
        elif isinstance(resource, BoardTarget):
            placement = self.inventory.board(resource.name).placement
            names = [placement.lock] if placement is not None else []
        elif isinstance(resource, ProbeTarget):
            probe = self.inventory.probe(resource.name)
            ports = range(probe.ports) if resource.port is None else [resource.port]
            names = [port_lock(probe.name, n) for n in ports]
        else:
            try:
                options = self.options(resource)
            except (NotFound, NotPresent):
                return []
            blocked: list[tuple[str, Holder | None]] = []
            for option in options:
                held = self._held(sorted(option.locks))
                if not held:
                    return []
                blocked.append(held[0])
            return blocked
        return self._held(sorted(names))

    def _held(self, names: Iterable[str]) -> list[tuple[str, Holder | None]]:
        locks = Locks(self.locks_dir)
        found = [(name, locks.holder_of(name)) for name in names]
        return [(name, holder) for name, holder in found if holder is not None]

    def _still_placed(self, picks: Mapping[Target, Pick]) -> bool:
        """Re-read each leased board's placement under the lease; False if one moved."""
        for pick in picks.values():
            if pick.board is not None and pick.port is not None:
                current = self.inventory.board(pick.board.name).placement
                if current is None or (current.probe, current.port) != (pick.probe.name, pick.port):
                    return False
            if pick.port is None and pick.boards != self.boards_on(pick.probe):
                pick.boards = self.boards_on(pick.probe)
        return True

    def lease_match(
        self,
        holder: Holder,
        *,
        spec: str | None = None,
        tags: Iterable[str] = (),
        wait: bool = False,
        on_wait: OnWait | None = None,
    ) -> Lease:
        """Lease the first free board with the spec `spec` (when given) and every tag in `tags`."""
        return self.lease([MatchTarget(spec, frozenset(tags))], holder, wait=wait, on_wait=on_wait)

    def lease_board(self, name: str, holder: Holder, *, wait: bool = False, on_wait: OnWait | None = None) -> Lease:
        """Lease the board called `name`, wherever it's placed."""
        return self.lease([BoardTarget(name)], holder, wait=wait, on_wait=on_wait)

    def lease_probe(
        self, name: str, holder: Holder, port: int | None = None, *, wait: bool = False, on_wait: OnWait | None = None
    ) -> Lease:
        """Lease one port of the probe called `name`, or all of them."""
        return self.lease([ProbeTarget(name, port)], holder, wait=wait, on_wait=on_wait)

    # Edits that move boards: each takes the leases of the ports involved, without waiting.

    def _guarded(
        self, locks: Locks | None, names: Callable[[], set[str]], holder: Holder | None, edit: Callable[[], R]
    ) -> R:
        own = locks if locks is not None else Locks(self.locks_dir)
        who = holder or holder_info(purpose="probectl inventory edit")
        while True:
            wanted = names()
            before = set(own.held)
            own.acquire(wanted, who)
            try:
                if names() == wanted:  # nothing moved while we took the locks
                    return edit()
            finally:
                own.release(set(own.held) - before)

    def _board_port_locks(self, board: str) -> set[str]:
        placement = self.inventory.board(board).placement
        return {placement.lock} if placement else set()

    def place(
        self,
        board: str,
        probe: str,
        port: int,
        *,
        holder: Holder | None = None,
        locks: Locks | None = None,
        verified: bool = False,
    ) -> Board | None:
        """Place `board` on `probe` port `port`, unplacing whatever was there. Returns the board that was there.

        Takes the leases of the board's old port and its new one (those `locks` doesn't hold already); a held one
        raises `Busy`.
        """
        p = self.inventory.probe(probe)
        if not 0 <= port < p.ports:
            raise BenchError(f"probe {probe} has ports 0-{p.ports - 1}, not {port}")
        return self._guarded(
            locks,
            lambda: self._board_port_locks(board) | {port_lock(probe, port)},
            holder,
            lambda: self.inventory.place(board, probe, port, verified=verified),
        )

    def unplace(self, board: str, *, holder: Holder | None = None, locks: Locks | None = None) -> None:
        """Take `board` off its port, taking that port's lease."""
        self._guarded(locks, lambda: self._board_port_locks(board), holder, lambda: self.inventory.unplace(board))

    def remove_board(self, name: str, *, holder: Holder | None = None) -> None:
        """Remove a board from the inventory, taking its port's lease if it's placed."""
        self._guarded(None, lambda: self._board_port_locks(name), holder, lambda: self.inventory.remove_board(name))

    def rename_board(self, name: str, new: str, *, holder: Holder | None = None) -> Board:
        """Rename a board, taking its port's lease if it's placed (a lease holder may know it by name)."""
        return self._guarded(
            None, lambda: self._board_port_locks(name), holder, lambda: self.inventory.rename_board(name, new)
        )

    def remove_probe(self, name: str, *, holder: Holder | None = None) -> None:
        """Remove a probe (its boards become unplaced), taking the leases of all its ports."""
        probe = self.inventory.probe(name)
        self._guarded(
            None,
            lambda: {port_lock(name, n) for n in range(probe.ports)},
            holder,
            lambda: self.inventory.remove_probe(name),
        )

    def add_board(
        self,
        name: str,
        chip: str,
        *,
        at: tuple[str, int] | None = None,
        holder: Holder | None = None,
        **fields: object,
    ) -> Board:
        """Add a board (fields as `Inventory.add_board`), and place it at `at` if given."""
        if at is not None:
            self.inventory.probe(at[0])
        board = self.inventory.add_board(name, chip, **fields)  # type: ignore[arg-type]
        if at is not None:
            try:
                self.place(name, at[0], at[1], holder=holder)
            except BaseException:
                self.inventory.remove_board(name)
                raise
            board = self.inventory.board(name)
        return board


def run_env(pick: Pick, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for a command run under `pick`: `base` (default ours), plus the pick's variables."""
    env = dict(os.environ if base is None else base)
    env.update(pick.env())
    return env
