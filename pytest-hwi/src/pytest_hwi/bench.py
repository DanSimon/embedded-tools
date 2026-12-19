"""`BenchRig`: a rig whose hardware comes from the machine's probectl inventory, by the facts its board's spec must
have (needs) and the tags its board or probe must have."""

from __future__ import annotations

import warnings
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from boardspec import Needs, Spec, SpecError, load_specs, spec_dir, unmet_text
from probectl import (
    AnyBoardTarget,
    Bench,
    Board,
    Lease,
    MatchTarget,
    NotFound,
    NotPresent,
    Option,
    Pick,
    Probe,
    ProbeTagTarget,
    Resource,
)
from probectl.chips import family_of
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


def _tagged(tags: frozenset[str]) -> str:
    """` tagged a, b`, or nothing for no tags."""
    return f" tagged {', '.join(sorted(tags))}" if tags else ""


@dataclass(frozen=True)
class _Resolution:
    """What a needs rig found on a bench: the specs that fit, the boards with them, and its target.

    `problem` says why no spec fits (or why the specs can't be read); `errors` are the specs that failed to load.
    """

    target: AnyBoardTarget
    #: The fitting specs, by name, in preference order (fewest facts first, then name).
    specs: Mapping[str, Spec]
    #: Every board whose spec fits, placed or not, in spec order and then by name.
    fitting: tuple[Board, ...]
    #: The fitting boards with every tag the rig asks for.
    tagged: tuple[Board, ...]
    #: The tagged boards placed on a non-manual probe: the target's boards.
    candidates: tuple[Board, ...]
    problem: str | None
    errors: tuple[str, ...]


class BenchRig(Rig[T]):
    """A rig on bench hardware: any free board whose spec has the facts `needs` names and that has every tag in
    `tags`, or a whole probe with every tag in `probe_tags`.

    A board rig gives `needs`, `tags` or both, and a probe rig `probe_tags` alone; anything else raises `ValueError`.
    The session leases the hardware with the rig locks. Once it has, `board` / `boards`, `probe`, `port` and
    `selector` say what the rig got, and `spec` the board's spec. Subclasses still implement `detect` and `open`.
    """

    def __init__(
        self,
        name: str,
        *,
        needs: str | Mapping[str, str] | Needs | None = None,
        tags: Iterable[str] = (),
        probe_tags: Iterable[str] = (),
        description: str = "",
        settle_s: float = 5.0,
    ) -> None:
        super().__init__(name, description=description, settle_s=settle_s)
        #: The tags the rig's board must have.
        self.tags = frozenset(tags)
        #: The tags the rig's probe must have, for a probe rig.
        self.probe_tags = frozenset(probe_tags)
        if self.probe_tags and (needs is not None or self.tags):
            raise ValueError("BenchRig takes probe_tags alone, or needs and tags for a board")
        if not self.probe_tags and needs is None and not self.tags:
            raise ValueError("BenchRig needs needs, tags or probe_tags")
        #: The facts the board's spec must have, for a needs rig.
        self.needs = Needs.parse(needs) if needs is not None else None
        self._pick: Pick | None = None
        #: A needs rig's resolution, with the session bench it was worked out on.
        self._resolved: tuple[Bench, _Resolution] | None = None
        self._spec: Spec | None = None

    @property
    def target(self) -> MatchTarget | ProbeTagTarget | AnyBoardTarget:
        """What the rig leases. A needs rig works it out from the specs and the inventory, once per session."""
        if self.needs is not None:
            return self._resolve().target
        if self.tags:
            return MatchTarget(tags=self.tags)
        return ProbeTagTarget(self.probe_tags)

    def _resolve(self) -> _Resolution:
        """The needs rig's specs and candidates on the session's bench, read once per session bench."""
        bench = session_bench()
        if self._resolved is None or self._resolved[0] is not bench:
            self._resolved = (bench, self._find(bench))
        return self._resolved[1]

    def _find(self, bench: Bench) -> _Resolution:
        """Read the specs in `BOARDSPEC_DIR`, keep those with every needed fact, and find the boards with them."""
        assert self.needs is not None
        # The target's `what` is part of its identity: rigs with the same needs and tags, in any order, are one pool
        # and share a board, while rigs with different needs or tags are two pools, even when the same boards fit both.
        what = str(Needs(tuple(sorted(self.needs.facts)))) + _tagged(self.tags)
        try:
            directory = spec_dir()
            loaded = load_specs(directory)
        except (LookupError, SpecError) as e:
            return _Resolution(AnyBoardTarget((), what), {}, (), (), (), str(e), ())
        errors = tuple(e.brief() for e in loaded.errors)
        specs = self.needs.fitting(loaded.specs)
        if not specs:
            return _Resolution(
                AnyBoardTarget((), what), {}, (), (), (), unmet_text(self.needs, loaded.specs, directory), errors
            )
        order = {spec.name: i for i, spec in enumerate(specs)}
        fitting = tuple(
            sorted((b for b in bench.boards() if b.spec in order), key=lambda b: (order[b.spec or ""], b.name))
        )
        tagged = tuple(b for b in fitting if self.tags <= b.tags)
        manual = {p.name for p in bench.probes() if p.manual}
        candidates = tuple(b for b in tagged if b.placement is not None and b.placement.probe not in manual)
        target = AnyBoardTarget(tuple(b.name for b in candidates), what)
        return _Resolution(target, {s.name: s for s in specs}, fitting, tagged, candidates, None, errors)

    def resources(self) -> list[Resource]:
        """The rig's board or probe."""
        return [self.target]

    def available(self) -> bool | None:
        """Whether a board (or probe) the rig would take is placed on a probe `probe-rs list` shows."""
        if self.needs is not None:
            resolved = self._resolve()
            if not resolved.candidates:
                return False
            try:
                return bool(session_bench().options(resolved.target))
            except (NotFound, NotPresent):
                return False
        return session_bench().available(self.target)

    def unavailable_reason(self) -> str | None:
        """Why a needs rig isn't on this machine: the text `where()` shows. None for a rig by tags alone."""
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
        """The leased board, for a board rig (None for a probe rig)."""
        return self.pick.board

    @property
    def boards(self) -> dict[int, Board]:
        """The boards the rig has, by port: every board placed on the probe, for a probe rig."""
        pick = self.pick
        if pick.board is not None and pick.port is not None:
            return {pick.port: pick.board}
        return dict(pick.boards)

    @property
    def spec(self) -> Spec:
        """The leased board's spec, loaded from `BOARDSPEC_DIR`. Only set while the session holds the lease; a
        `RuntimeError` for a probe rig, or a board with no spec."""
        board = self.board
        if board is None:
            raise RuntimeError(f"rig {self.name} has no spec: it leases a probe, not a board")
        name = board.spec
        if name is None:
            raise RuntimeError(f"rig {self.name}'s board {board.name} has no spec")
        if self._spec is None or self._spec.name != name:
            known = self._resolved[1].specs if self._resolved is not None else {}
            self._spec = known.get(name) or Spec.load(spec_dir(), name)
        return self._spec

    @property
    def port(self) -> str | None:
        """The leased port's name (`swd4.2`), for a board rig."""
        pick = self.pick
        return pick.probe.port_name(pick.port) if pick.port is not None else None

    @property
    def selector(self) -> str:
        """The probe-rs selector of the leased port, or of the probe for a probe rig."""
        return self.pick.selector

    def verify(self) -> None:
        """Check, by its device ID, that the leased port has the board the inventory says.

        Only a board rig whose board has a recorded device ID that can be read without disturbing the board is
        checked: not an RP2040's, whose read reboots it (`probectl scan` checks those). An unreadable ID is a warning.
        """
        board = self.board
        if board is None or board.device_id is None:
            return
        family = family_of(board.chip)
        if family is not None and family.uid_kind == "routine":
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
        label = str(self.target)
        probes = {p.name: p for p in bench.probes()}
        try:
            options = {option.key: option for option in bench.options(self.target)}
        except (NotFound, NotPresent):
            options = {}
        if self.tags:
            found = bench.find_boards(tags=self.tags)
            if not found:
                return f"not on this machine (no {label} is placed on a non-manual probe)"
            entries = []
            for b in found:
                assert b.placement is not None
                text = f"{b.name} on {b.placement.port_name}"
                entries.append((text, bench.is_present(probes[b.placement.probe]), options.get(b.name)))
        else:
            tagged = bench.find_probes(self.probe_tags)
            if not tagged:
                return f"not on this machine (no {label} that isn't manual)"
            entries = []
            for p in tagged:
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
        what = f"{self.needs}{_tagged(self.tags)}"
        probes = {p.name: p for p in bench.probes()}
        try:
            options = {option.key: option for option in bench.options(resolved.target)}
        except (NotFound, NotPresent):
            options = {}

        def on(board: Board) -> str:
            assert board.placement is not None
            return f"{board.name} on {board.placement.port_name} ({board.spec})"

        present = [b for b in resolved.candidates if b.placement and bench.is_present(probes[b.placement.probe])]
        if present:
            entries = "; ".join(f"{on(b)}, {_lease_state(bench, options.get(b.name))}" for b in present)
            return f"{what}: {entries}{skipped}"
        if resolved.candidates and bench.probe_rs_error:
            entries = "; ".join(on(b) for b in resolved.candidates)
            return f"can't look for it ({what}: {entries}; {bench.probe_rs_error}){skipped}"
        names = list(resolved.specs)
        fit = f"{', '.join(names)} {'fits' if len(names) == 1 else 'fit'}"
        either = " or ".join(names)
        if not resolved.fitting:
            return f"{fit}, but no board has spec {either} (`probectl board set BOARD --spec {names[0]}`){skipped}"
        tagged = _tagged(self.tags)
        if not resolved.tagged:
            tags = " ".join(f"--tag {tag}" for tag in sorted(self.tags))
            return f"{fit}, but no {either} board is{tagged} (`probectl board set BOARD {tags}`){skipped}"
        why = ", ".join(f"{b.name} ({_unleasable(b, probes)})" for b in resolved.tagged)
        return f"{fit}, but no {either} board{tagged} can be leased: {why}{skipped}"


def _unleasable(board: Board, probes: Mapping[str, Probe]) -> str:
    """Why a board with a fitting spec and the tags isn't a candidate on USB: unplaced, manual probe, or not on USB."""
    if board.placement is None:
        return "not placed"
    if probes[board.placement.probe].manual:
        return f"{board.placement.port_name}, manual probe"
    return f"{board.placement.port_name}, probe not on USB"


def ready_details(rig: BenchRig[Any], warned: list[warnings.WarningMessage]) -> list[str]:
    """What a checked bench rig got, and whether its board's device ID was checked (`warned`: `verify`'s warnings).

    A board with a spec is followed by its spec's name: `nrf52833-3 on swd4.0 (widget5_1)`."""
    pick = rig.pick
    if pick.board is None:
        return [pick.probe.name]
    spec = f" ({pick.board.spec})" if pick.board.spec else ""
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
