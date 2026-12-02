"""`BenchRig`: a rig whose hardware comes from the machine's probectl inventory, by its project's profile label or by
the facts its board's spec must have (needs)."""

from __future__ import annotations

import warnings
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from boardspec import LABEL, Needs, Spec, SpecError, load_specs, spec_dir, unmet_text
from probectl import (
    AnyBoardTarget,
    Bench,
    Board,
    Lease,
    NotFound,
    NotPresent,
    Option,
    Pick,
    Probe,
    ProbeProfileTarget,
    ProfileTarget,
    Resource,
)
from probectl.inventory import port_name
from pytest_hwi.holders import held_text, lock_text
from pytest_hwi.rig import Rig

T = TypeVar("T")

#: The session's bench, opened on first use and closed when the session ends.
_bench: Bench | None = None


class WrongBoard(Exception):
    """The board on a leased port isn't the one the inventory says is there."""


class BenchWarning(UserWarning):
    """Something about the bench that doesn't stop a test, such as a device ID that can't be read."""


def session_bench() -> Bench:
    """Return the session's bench: the inventory (read-only if missing) and one cached `probe-rs list`."""
    global _bench
    if _bench is None:
        _bench = Bench.open(create=False)
    return _bench


def close_session_bench() -> None:
    """Close the session's bench, so the next session reads the inventory and `probe-rs list` afresh."""
    global _bench
    if _bench is not None:
        _bench.close()
        _bench = None


def probe_rs_problem() -> str | None:
    """Why the session's bench couldn't list probes (probe-rs not installed, say), if it tried and has probes to find.

    None when the session opened no bench or its inventory declares no probes, so a CI machine stays quiet.
    """
    if _bench is None or not _bench.probe_rs_error or not _bench.probes():
        return None
    return _bench.probe_rs_error


@dataclass(frozen=True)
class _Resolution:
    """What a needs rig found on a bench: the specs that fit, the boards labelled with them, and its target.

    `problem` says why no spec fits (or why the specs can't be read); `errors` are the specs that failed to load.
    """

    target: AnyBoardTarget
    #: The fitting specs, by name, in preference order (fewest facts first, then name).
    specs: Mapping[str, Spec]
    #: Every board labelled `boardspec=<a fitting spec>`, placed or not, in spec order and then by name.
    labelled: tuple[Board, ...]
    #: The labelled boards placed on a non-manual probe: the target's boards.
    candidates: tuple[Board, ...]
    problem: str | None
    errors: tuple[str, ...]


class BenchRig(Rig[T]):
    """A rig on bench hardware: any free board labelled `profile` for `project`, any free board whose spec has the
    facts `needs` names, or a whole probe labelled `probe_profile`.

    The session leases the hardware with the rig locks. Once it has, `board` / `boards`, `probe`, `port` and
    `selector` say what the rig got, and `spec` the board's spec for a needs rig. Subclasses still implement
    `detect` and `open`.
    """

    def __init__(
        self,
        name: str,
        *,
        project: str,
        profile: str | None = None,
        probe_profile: str | None = None,
        needs: str | Mapping[str, str] | Needs | None = None,
        description: str = "",
        settle_s: float = 5.0,
    ) -> None:
        super().__init__(name, description=description, settle_s=settle_s)
        if [profile, probe_profile, needs].count(None) != 2:
            raise ValueError("BenchRig takes exactly one of profile, probe_profile and needs")
        if not project:
            raise ValueError("BenchRig needs a project")
        self.project = project
        self.profile = profile
        self.probe_profile = probe_profile
        #: The facts the board's spec must have, for a needs rig.
        self.needs = Needs.parse(needs) if needs is not None else None
        self._pick: Pick | None = None
        #: A needs rig's resolution, with the session bench it was worked out on.
        self._resolved: tuple[Bench, _Resolution] | None = None
        self._spec: Spec | None = None

    @property
    def target(self) -> ProfileTarget | ProbeProfileTarget | AnyBoardTarget:
        """What the rig leases. A needs rig works it out from the specs and the inventory, once per session."""
        if self.needs is not None:
            return self._resolve().target
        if self.profile is not None:
            return ProfileTarget(self.project, self.profile)
        assert self.probe_profile is not None
        return ProbeProfileTarget(self.project, self.probe_profile)

    def _resolve(self) -> _Resolution:
        """The needs rig's specs and candidates on the session's bench, read once per session bench."""
        bench = session_bench()
        if self._resolved is None or self._resolved[0] is not bench:
            self._resolved = (bench, self._find(bench))
        return self._resolved[1]

    def _find(self, bench: Bench) -> _Resolution:
        """Read the specs in `BOARDSPEC_DIR`, keep those with every needed fact, and find the boards labelled so."""
        assert self.needs is not None
        # The target's `what` is part of its identity: rigs with the same needs, in any order, are one pool and share
        # a board, while rigs with different needs are two pools, even when the same boards fit both.
        what = str(Needs(tuple(sorted(self.needs.facts))))
        try:
            directory = spec_dir()
            loaded = load_specs(directory)
        except (LookupError, SpecError) as e:
            return _Resolution(AnyBoardTarget((), what), {}, (), (), str(e), ())
        errors = tuple(e.brief() for e in loaded.errors)
        fitting = self.needs.fitting(loaded.specs)
        if not fitting:
            return _Resolution(
                AnyBoardTarget((), what), {}, (), (), unmet_text(self.needs, loaded.specs, directory), errors
            )
        order = {spec.name: i for i, spec in enumerate(fitting)}
        labelled = tuple(
            sorted(
                (b for b in bench.boards() if b.profiles.get(LABEL) in order),
                key=lambda b: (order[b.profiles[LABEL]], b.name),
            )
        )
        manual = {p.name for p in bench.probes() if p.manual}
        candidates = tuple(b for b in labelled if b.placement is not None and b.placement.probe not in manual)
        target = AnyBoardTarget(tuple(b.name for b in candidates), what)
        return _Resolution(target, {s.name: s for s in fitting}, labelled, candidates, None, errors)

    def resources(self) -> list[Resource]:
        """The rig's board or probe."""
        return [self.target]

    def available(self) -> bool | None:
        """Whether a board (or probe) with the rig's label, or a board a needs rig fits, is placed on a probe
        `probe-rs list` shows."""
        if self.needs is not None:
            resolved = self._resolve()
            if not resolved.candidates:
                return False
            try:
                return bool(session_bench().options(resolved.target))
            except (NotFound, NotPresent):
                return False
        return session_bench().available(self.project, profile=self.profile, probe_profile=self.probe_profile)

    def unavailable_reason(self) -> str | None:
        """Why a needs rig isn't on this machine: the text `where()` shows. None for a label rig."""
        return self.where() if self.needs is not None else None

    def leased(self, lease: Lease | None) -> None:
        """Take the rig's pick from the session's lease."""
        self._pick = lease.picks.get(self.target) if lease is not None else None
        self._spec = None

    @property
    def pick(self) -> Pick:
        """What the session's lease got for this rig. Only set while the session holds it."""
        if self._pick is None:
            raise RuntimeError(f"rig {self.name} holds no lease: its hardware is only known while its tests run")
        return self._pick

    @property
    def probe(self) -> Probe:
        """The probe the rig's board is on, or the leased probe."""
        return self.pick.probe

    @property
    def board(self) -> Board | None:
        """The leased board, for a `profile` rig (None for a `probe_profile` rig)."""
        return self.pick.board

    @property
    def boards(self) -> dict[int, Board]:
        """The boards the rig has, by port: every board placed on the probe, for a `probe_profile` rig."""
        pick = self.pick
        if pick.board is not None and pick.port is not None:
            return {pick.port: pick.board}
        return dict(pick.boards)

    @property
    def spec(self) -> Spec:
        """The leased board's spec, for a needs rig: the one its `boardspec` label names. Only set while the session
        holds the lease."""
        if self.needs is None:
            raise RuntimeError(f"rig {self.name} has no spec: only a rig with needs has one")
        board = self.board
        assert board is not None
        name = board.profiles.get(LABEL)
        if name is None:
            raise RuntimeError(f"rig {self.name}'s board {board.name} has no {LABEL} label")
        if self._spec is None or self._spec.name != name:
            known = self._resolved[1].specs if self._resolved is not None else {}
            self._spec = known.get(name) or Spec.load(spec_dir(), name)
        return self._spec

    @property
    def port(self) -> str | None:
        """The leased port's name (`swd4.2`), for a `profile` rig."""
        pick = self.pick
        return pick.probe.port_name(pick.port) if pick.port is not None else None

    @property
    def selector(self) -> str:
        """The probe-rs selector of the leased port, or of the probe for a `probe_profile` rig."""
        return self.pick.selector

    def verify(self) -> None:
        """Check, by its device ID, that the leased port has the board the inventory says.

        Only a board rig (`profile` or `needs`) whose board has a recorded device ID is checked. An unreadable ID is
        a warning.
        """
        board = self.board
        if board is None or board.device_id is None:
            return
        bench = session_bench()
        found = bench.read_device_id(self.selector, board.chip)
        if found is None:
            warnings.warn(
                f"rig {self.name}: couldn't read the device ID on {self.port}, so it isn't checked to be {board.name}",
                BenchWarning,
                stacklevel=2,
            )
            return
        if found == board.device_id:
            return
        other = bench.inventory.board_with_device_id(found)
        what = other.name if other is not None else f"an unknown board (device ID {found})"
        raise WrongBoard(f"{self.port} has {what}, not {board.name}; run `probectl scan`")

    def where(self) -> str:
        """The boards (or probes) this machine has for the rig, and who holds them, or why it has none."""
        if self.needs is not None:
            return self._needs_where()
        bench = session_bench()
        label = f"{self.project}={self.profile or self.probe_profile}"
        probes = {p.name: p for p in bench.probes()}
        try:
            options = {option.key: option for option in bench.options(self.target)}
        except (NotFound, NotPresent):
            options = {}
        if self.profile is not None:
            found = bench.find_boards(self.project, self.profile)
            if not found:
                return f"not on this machine (no board labelled {label})"
            entries = []
            for b in found:
                assert b.placement is not None
                text = f"{b.name} on {b.placement.port_name}"
                entries.append((text, bench.is_present(probes[b.placement.probe]), options.get(b.name)))
        else:
            assert self.probe_profile is not None
            labelled = bench.find_probes(self.project, self.probe_profile)
            if not labelled:
                return f"not on this machine (no probe labelled {label})"
            entries = []
            for p in labelled:
                on = bench.boards_on(p)
                ports = ", ".join(f"{port_name(p.name, n)} {on[n].name}" for n in sorted(on)) or "no boards placed"
                entries.append((f"{p.name} ({ports})", bench.is_present(p), options.get(p.name)))
        present = [f"{text}, {_lease_state(bench, option)}" for text, ok, option in entries if ok]
        if present:
            return f"{label}: {'; '.join(present)}"
        absent = "; ".join(text for text, _, _ in entries)
        if bench.probe_rs_error:
            return f"can't look for it ({label}: {absent}; {bench.probe_rs_error})"
        return f"not on this machine ({label}: {absent}, probe not on USB)"

    def _needs_where(self) -> str:
        """`where()` for a needs rig: its candidates on USB with their specs and holders, or why it has none, and the
        specs that failed to load."""
        resolved = self._resolve()
        skipped = "".join(f"; skipped {e}" for e in resolved.errors)
        if resolved.problem is not None:
            return resolved.problem + skipped
        bench = session_bench()
        what = str(self.needs)
        probes = {p.name: p for p in bench.probes()}
        try:
            options = {option.key: option for option in bench.options(resolved.target)}
        except (NotFound, NotPresent):
            options = {}

        def on(board: Board) -> str:
            assert board.placement is not None
            return f"{board.name} on {board.placement.port_name} ({board.profiles[LABEL]})"

        present = [b for b in resolved.candidates if b.placement and bench.is_present(probes[b.placement.probe])]
        if present:
            entries = "; ".join(f"{on(b)}, {_lease_state(bench, options.get(b.name))}" for b in present)
            return f"{what}: {entries}{skipped}"
        if resolved.candidates and bench.probe_rs_error:
            entries = "; ".join(on(b) for b in resolved.candidates)
            return f"can't look for it ({what}: {entries}; {bench.probe_rs_error}){skipped}"
        names = list(resolved.specs)
        fit = f"{', '.join(names)} {'fits' if len(names) == 1 else 'fit'}"
        labels = " or ".join(f"{LABEL}={name}" for name in names)
        if not resolved.labelled:
            return f"{fit}, but no board is labelled {labels}{skipped}"
        why = ", ".join(f"{b.name} ({_unleasable(b, probes)})" for b in resolved.labelled)
        return f"{fit}, but no board labelled {labels} can be leased: {why}{skipped}"


def _unleasable(board: Board, probes: Mapping[str, Probe]) -> str:
    """Why a board labelled with a fitting spec isn't a candidate on USB: unplaced, manual probe, or not on USB."""
    if board.placement is None:
        return "not placed"
    if probes[board.placement.probe].manual:
        return f"{board.placement.port_name}, manual probe"
    return f"{board.placement.port_name}, probe not on USB"


def ready_details(rig: BenchRig[Any], warned: list[warnings.WarningMessage]) -> list[str]:
    """What a checked bench rig got, and whether its board's device ID was checked (`warned`: `verify`'s warnings).

    A needs rig's board is followed by its spec's name: `nrf52833-3 on swd4.0 (widget5_1)`."""
    pick = rig.pick
    if pick.board is None:
        return [pick.probe.name]
    spec = f" ({pick.board.profiles[LABEL]})" if rig.needs is not None and LABEL in pick.board.profiles else ""
    details = [f"{pick.board.name} on {rig.port}{spec}"]
    if pick.board.device_id is not None:
        unread = any(issubclass(w.category, BenchWarning) for w in warned)
        details.append("device ID not checked (couldn't read it)" if unread else "device ID checked")
    return details


def _lease_state(bench: Bench, option: Option | None) -> str:
    """`free`, or who holds a lock of a lease candidate (naming the port when the candidate has several)."""
    if option is None:
        return "free"
    for name in sorted(option.locks):
        holder = bench.holder_of(name)
        if holder is not None:
            text = held_text(holder)
            return f"{lock_text(name).split(' ', 1)[-1]} {text}" if len(option.locks) > 1 else text
    return "free"
